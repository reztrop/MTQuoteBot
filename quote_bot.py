"""Post messages with three green reactions and retain their quote IDs."""

import asyncio
import logging
import os
import re
from pathlib import Path

import discord
from discord.ext import commands

from quote_store import MessageLocks, QuoteStore


QUOTES_CHANNEL_ID = 1440372391845953606
QUOTE_EMOJI = "🟢"
MIN_REACTIONS = 3
JUMP_LINK = re.compile(
    r"https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/"
    r"(\d+)/(\d+)/(\d+)"
)
logger = logging.getLogger(__name__)


def original_ids(message, bot_id, guild_id):
    """Recover the source IDs from an existing quote authored by this bot."""
    if message.author.id != bot_id:
        return None
    links = []
    for embed in message.embeds:
        if embed.author.url:
            links.append(embed.author.url)
        if embed.description:
            links.append(embed.description)
    if message.content:
        links.append(message.content)
    for link in links:
        match = JUMP_LINK.search(link)
        if match and int(match[1]) == guild_id:
            return int(match[3]), int(match[2])
    return None


def reaction_count(message):
    return next(
        (reaction.count for reaction in message.reactions
         if str(reaction.emoji) == QUOTE_EMOJI), 0
    )


def quote_embed(message, count):
    content = message.content or ""
    if getattr(message.flags, "is_voice_message", False):
        content = "🎙️ **Voice Message**" + ("\n" + content if content else "")
    attachments = "\n".join(item.url for item in message.attachments)
    if attachments:
        content += ("\n" if content else "") + attachments
    if not content:
        content = "*[Message had no text]*"
    if len(content) > 4096:
        content = content[:4095] + "…"
    embed = discord.Embed(description=content, color=discord.Color.green())
    embed.set_author(
        name=message.author.display_name,
        icon_url=message.author.display_avatar.url,
        url=message.jump_url,
    )
    embed.set_footer(text=f"🟢 {count} reactions")
    return embed


class QuoteBot(commands.Bot):
    def __init__(self, store=None):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.reactions = True
        super().__init__(command_prefix="!", intents=intents)
        self.store = store
        self.message_locks = MessageLocks()
        self.tracking_ready = False
        self.recovery_lock = asyncio.Lock()

    async def setup_hook(self):
        if self.store is None:
            default = Path(__file__).parent / "data" / "quotes.sqlite3"
            self.store = QuoteStore(os.getenv("QUOTE_STATE_DB", str(default)))

    async def quote_channel(self):
        channel = self.get_channel(QUOTES_CHANNEL_ID)
        return channel if channel is not None else await self.fetch_channel(QUOTES_CHANNEL_ID)

    async def initialize_tracking(self):
        async with self.recovery_lock:
            if self.tracking_ready:
                return True
            try:
                channel = await self.quote_channel()
                cursor = self.store.scan_cursor()
                after = discord.Object(id=cursor) if cursor else None
                imported = 0
                async for message in channel.history(limit=None, after=after, oldest_first=True):
                    ids = original_ids(message, self.user.id, channel.guild.id)
                    if ids:
                        imported += self.store.import_quote(ids[0], ids[1], message.id)
                    cursor = message.id
                self.store.finish_scan(cursor)
                self.tracking_ready = True
                logger.info("Quote tracking ready; recovered %s existing quotes", imported)
                return True
            except discord.HTTPException:
                logger.exception("Unable to recover quote history; check channel access and Read Message History")
                return False

    async def on_ready(self):
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        await self.initialize_tracking()

    async def sync_reaction(self, channel_id, message_id, allow_create):
        if not await self.initialize_tracking():
            return
        async with self.message_locks.hold(message_id):
            try:
                tracked = self.store.get(message_id)
                if tracked is None and not allow_create:
                    return
                source_id = tracked[0] if tracked else channel_id
                source_channel = self.get_channel(source_id)
                if source_channel is None:
                    source_channel = await self.fetch_channel(source_id)
                try:
                    original = await source_channel.fetch_message(message_id)
                except discord.NotFound:
                    return
                count = reaction_count(original)
                channel = await self.quote_channel()
                if tracked:
                    try:
                        quote = await channel.fetch_message(tracked[1])
                    except discord.NotFound:
                        self.store.remove(message_id)
                    else:
                        if quote.embeds:
                            embed = quote.embeds[0]
                            embed.set_footer(text=f"🟢 {count} reactions")
                            await quote.edit(embed=embed)
                        return
                if allow_create and count >= MIN_REACTIONS:
                    quote = await channel.send(embed=quote_embed(original, count))
                    self.store.save(message_id, source_id, quote.id)
            except discord.HTTPException:
                logger.exception("Discord request failed while synchronizing quote for message %s", message_id)

    async def on_raw_reaction_add(self, payload):
        if payload.user_id == self.user.id or str(payload.emoji) != QUOTE_EMOJI:
            return
        await self.sync_reaction(payload.channel_id, payload.message_id, allow_create=True)

    async def on_raw_reaction_remove(self, payload):
        if str(payload.emoji) == QUOTE_EMOJI:
            await self.sync_reaction(payload.channel_id, payload.message_id, allow_create=False)

    async def on_raw_reaction_clear(self, payload):
        await self.sync_reaction(payload.channel_id, payload.message_id, allow_create=False)

    async def on_raw_reaction_clear_emoji(self, payload):
        if str(payload.emoji) == QUOTE_EMOJI:
            await self.sync_reaction(payload.channel_id, payload.message_id, allow_create=False)

    async def close(self):
        try:
            await super().close()
        finally:
            if self.store is not None:
                self.store.close()
                self.store = None


if __name__ == "__main__":
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_BOT_TOKEN environment variable not set.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    QuoteBot().run(token, log_handler=None)
