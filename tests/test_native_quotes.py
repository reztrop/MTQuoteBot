import asyncio
import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from quote_bot import QuoteBot, native_card
from quote_store import QuoteStore


async def empty_history(**kwargs):
    if False:
        yield None


class PairStoreTests(unittest.TestCase):
    def test_legacy_database_upgrades_and_pair_survives_reopening(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "quotes.sqlite3"
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE quotes (original_message_id INTEGER PRIMARY KEY, original_channel_id INTEGER NOT NULL, quote_message_id INTEGER NOT NULL UNIQUE)")
            old.execute("INSERT INTO quotes VALUES (1000, 100, 2000)")
            old.commit()
            old.close()
            store = QuoteStore(path)
            self.assertEqual(store.get(1000), (100, 2000))
            self.assertIsNone(store.voice_id(1000))
            nonce = store.voice_nonce(1000)
            store.set_voice(1000, 3000)
            store.save(1000, 100, 2000)
            store.close()
            store = QuoteStore(path)
            self.assertEqual(store.voice_id(1000), 3000)
            self.assertEqual(store.voice_nonce(1000), nonce)
            store.clear_voice(1000)
            self.assertNotEqual(store.voice_nonce(1000), nonce)
            store.close()

    def test_replacing_card_clears_its_previous_player(self):
        with tempfile.TemporaryDirectory() as folder:
            store = QuoteStore(Path(folder) / "state.sqlite3")
            store.save(1000, 100, 2000)
            store.set_voice(1000, 3000)
            store.save(1000, 100, 2001)
            self.assertIsNone(store.voice_id(1000))
            store.close()


class NativeQuoteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "quotes.sqlite3"
        self.bot = QuoteBot(QuoteStore(self.path))
        self.bot._connection.user = SimpleNamespace(id=999)
        self.bot.tracking_ready = True
        self.audio = SimpleNamespace(
            id=7000, size=16000, filename="voice-message.ogg", duration=3.2,
            waveform=b"\x01\x02\x03", url="https://example.com/voice.ogg",
            is_voice_message=lambda: True,
        )
        self.original = SimpleNamespace(
            id=1000, channel=SimpleNamespace(id=100), content="", attachments=[self.audio],
            flags=discord.MessageFlags(voice=True),
            author=SimpleNamespace(display_name="Example", display_avatar=SimpleNamespace(url="https://example.com/avatar.png")),
            jump_url="https://discord.com/channels/10/100/1000",
            reactions=[SimpleNamespace(emoji="🟢", count=3)],
        )
        self.card = self.make_card(2000)
        self.player = SimpleNamespace(id=3000, author=SimpleNamespace(id=999), flags=discord.MessageFlags(voice=True), attachments=[self.audio], delete=AsyncMock())
        self.messages = {2000:self.card, 3000:self.player}

        async def fetch(message_id):
            if message_id not in self.messages:
                raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
            return self.messages[message_id]

        self.channel = SimpleNamespace(
            guild=SimpleNamespace(id=10, filesize_limit=1000000), history=Mock(side_effect=empty_history),
            send=AsyncMock(return_value=self.card), fetch_message=AsyncMock(side_effect=fetch),
        )
        self.bot.quote_channel = AsyncMock(return_value=self.channel)
        self.source = SimpleNamespace(fetch_message=AsyncMock(return_value=self.original))
        self.bot.get_channel = Mock(return_value=self.source)
        self.sender_patch = patch("quote_bot.send_native_voice", new_callable=AsyncMock)
        self.sender = self.sender_patch.start()
        self.sender.return_value = self.player

    def make_card(self, message_id):
        return SimpleNamespace(id=message_id, author=SimpleNamespace(id=999),
                               embeds=[native_card(self.original, 3)], content="",
                               flags=discord.MessageFlags(), attachments=[], edit=AsyncMock(), delete=AsyncMock())

    async def asyncTearDown(self):
        self.sender_patch.stop()
        await self.bot.close()
        self.folder.cleanup()

    async def test_new_voice_quote_is_small_card_and_native_player(self):
        await self.bot.sync_reaction(100, 1000, True)
        self.channel.send.assert_awaited_once()
        self.sender.assert_awaited_once()
        kwargs = self.channel.send.call_args.kwargs
        self.assertNotIn("file", kwargs)
        self.assertEqual(kwargs["embed"].description, "🎙️ Voice message · 0:03")
        self.assertEqual(kwargs["embed"].footer.text, "🟢 3 reactions")
        self.assertNotIn("preview", kwargs["embed"].footer.text.lower())
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_count_changes_update_card_without_touching_native_audio(self):
        self.bot.store.save(1000, 100, 2000)
        self.bot.store.set_voice(1000, 3000)
        self.original.reactions[0].count = 2
        await self.bot.sync_reaction(100, 1000, False)
        self.card.edit.assert_awaited_once()
        self.assertEqual(self.card.edit.call_args.kwargs["embed"].footer.text, "🟢 2 reactions")
        self.sender.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_restart_uses_saved_native_id(self):
        self.bot.store.save(1000, 100, 2000)
        self.bot.store.set_voice(1000, 3000)
        self.bot.store.close()
        self.bot.store = QuoteStore(self.path)
        await self.bot.sync_reaction(100, 1000, True)
        self.sender.assert_not_awaited()
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_deleted_player_is_recreated_with_new_nonce(self):
        self.bot.store.save(1000, 100, 2000)
        self.bot.store.set_voice(1000, 3999)
        old_nonce = self.bot.store.voice_nonce(1000)
        await self.bot.sync_reaction(100, 1000, True)
        self.sender.assert_awaited_once()
        self.assertNotEqual(self.sender.call_args.kwargs["nonce"], old_nonce)
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_orphan_player_is_recovered_before_reposting(self):
        self.bot.store.save(1000, 100, 2000)

        async def history(**kwargs):
            yield self.player

        self.channel.history.side_effect = history
        await self.bot.sync_reaction(100, 1000, True)
        self.sender.assert_not_awaited()
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_failed_native_send_keeps_card_and_retries_same_nonce(self):
        self.sender.side_effect = asyncio.TimeoutError()
        with self.assertLogs("quote_bot", level="ERROR"):
            await self.bot.sync_reaction(100, 1000, True)
        old_nonce = self.sender.call_args.kwargs["nonce"]
        self.assertIsNone(self.bot.store.voice_id(1000))
        self.assertIn("Recording unavailable", self.card.edit.call_args.kwargs["embed"].description)
        self.sender.side_effect = None
        await self.bot.sync_reaction(100, 1000, True)
        self.assertEqual(self.sender.call_args.kwargs["nonce"], old_nonce)
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_oversize_recording_does_not_attempt_upload(self):
        self.channel.guild.filesize_limit = 100
        with self.assertLogs("quote_bot", level="ERROR"):
            await self.bot.sync_reaction(100, 1000, True)
        self.sender.assert_not_awaited()
        self.assertEqual(self.bot.store.get(1000), (100, 2000))

    async def test_legacy_quote_replaced_only_after_native_player_succeeds(self):
        old = SimpleNamespace(id=1500, embeds=[discord.Embed(description="🎙️ **Voice Message**")], delete=AsyncMock(), edit=AsyncMock())
        self.messages[1500] = old
        self.bot.store.save(1000, 100, 1500)
        await self.bot.sync_reaction(100, 1000, True)
        old.delete.assert_awaited_once()
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_failed_legacy_conversion_preserves_original_quote(self):
        old = SimpleNamespace(id=1500, embeds=[discord.Embed(description="🎙️ **Voice Message**")], delete=AsyncMock(), edit=AsyncMock())
        self.messages[1500] = old
        self.bot.store.save(1000, 100, 1500)
        self.sender.side_effect = asyncio.TimeoutError()
        with self.assertLogs("quote_bot", level="ERROR"):
            await self.bot.sync_reaction(100, 1000, True)
        old.delete.assert_not_awaited()
        self.card.delete.assert_awaited_once()
        self.assertEqual(self.bot.store.get(1000), (100, 1500))

    async def test_history_rebuilds_both_parts_of_a_native_pair(self):
        self.bot.tracking_ready = False

        async def history(**kwargs):
            yield self.card
            yield self.player

        self.channel.history.side_effect = history
        self.assertTrue(await self.bot.initialize_tracking())
        self.assertEqual(self.bot.store.get(1000), (100, 2000))
        self.assertEqual(self.bot.store.voice_id(1000), 3000)

    async def test_concurrent_voice_events_create_one_pair(self):
        async def delayed_send(*args, **kwargs):
            await asyncio.sleep(0)
            return self.player

        self.sender.side_effect = delayed_send
        await asyncio.gather(*(self.bot.sync_reaction(100, 1000, True) for _ in range(10)))
        self.channel.send.assert_awaited_once()
        self.sender.assert_awaited_once()

    async def test_different_voice_quotes_keep_their_card_player_order(self):
        second = copy.copy(self.original)
        second.id = 1001
        self.source.fetch_message.side_effect = lambda message_id: self.original if message_id == 1000 else second
        order = []

        async def card_send(**kwargs):
            order.append("card")
            await asyncio.sleep(0)
            return self.make_card(2000 + len(order))

        async def voice_send(*args, **kwargs):
            order.append("voice")
            await asyncio.sleep(0)
            return SimpleNamespace(id=3000 + len(order))

        self.channel.send.side_effect = card_send
        self.sender.side_effect = voice_send
        await asyncio.gather(self.bot.sync_reaction(100, 1000, True), self.bot.sync_reaction(100, 1001, True))
        self.assertEqual(order, ["card", "voice", "card", "voice"])


if __name__ == "__main__":
    unittest.main()
