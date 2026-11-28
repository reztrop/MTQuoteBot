"""Post messages with three green reactions and retain their quote IDs."""

import asyncio
import logging
import os
import re
from pathlib import Path

import aiohttp
import discord
from discord.ext import commands

from quote_store import MessageLocks, QuoteStore


QUOTES_CHANNEL_ID = 1440372391845953606
QUOTE_EMOJI = "🟢"
MIN_REACTIONS = 3
VOICE_DOWNLOAD_TIMEOUT = 30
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


def voice_attachment(message):
    """Find native voice audio using discord.py's flag and attachment metadata."""
    for attachment in message.attachments:
        if attachment.is_voice_message():
            return attachment
    if message.flags.voice and message.attachments:
        return message.attachments[0]
    return None


def is_voice_message(message):
    return message.flags.voice or voice_attachment(message) is not None


async def prepare_voice_audio(message, channel, existing_attachments=()):
    """Return the upload file, whether audio is copied, and an optional status."""
    attachment = voice_attachment(message)
    if attachment is None:
        note = (
            "Recording unavailable. Open the original message to listen."
            if is_voice_message(message) else None
        )
        return None, False, note
    if any(item.filename == attachment.filename and item.size == attachment.size
           for item in existing_attachments):
        return None, True, None
    if attachment.size > channel.guild.filesize_limit:
        logger.warning("Voice recording exceeds the upload limit for message %s", message.id)
        return None, False, "Recording exceeds this server's upload limit. Open the original message to listen."
    try:
        audio = await asyncio.wait_for(attachment.to_file(), timeout=VOICE_DOWNLOAD_TIMEOUT)
        return audio, True, None
    except (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError):
        logger.exception("Unable to copy voice recording for message %s", message.id)
        return None, False, "Audio copy unavailable. Open the original message to listen."


def quote_embed(message, count, *, audio_copied=False, audio_note=None):
    content = message.content or ""
    if is_voice_message(message):
        content = "🎙️ **Voice Message**" + ("\n" + content if content else "")
    audio = voice_attachment(message) if audio_copied else None
    attachments = "\n".join(
        item.url for item in message.attachments
        if audio is None or item.id != audio.id
    )
    if attachments:
        content += ("\n" if content else "") + attachments
    if audio_note:
        content += ("\n\n" if content else "") + audio_note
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

    async def publish_quote(self, original, channel, count, existing=None):
        attachments = existing.attachments if existing is not None else ()
        audio, copied, note = await prepare_voice_audio(original, channel, attachments)
        try:
            if existing is not None and not is_voice_message(original):
                if not existing.embeds:
                    return existing
                embed = existing.embeds[0]
                embed.set_footer(text=f"🟢 {count} reactions")
            else:
                embed = quote_embed(original, count, audio_copied=copied, audio_note=note)
            if existing is not None:
                kwargs = {"embed": embed}
                if audio is not None:
                    kwargs["attachments"] = [*attachments, audio]
                return await existing.edit(**kwargs)
            kwargs = {"embed": embed}
            if audio is not None:
                kwargs["file"] = audio
            return await channel.send(**kwargs)
        finally:
            if audio is not None:
                # Attachment.to_file wraps a caller-owned BytesIO buffer.
                audio.close()
                audio.fp.close()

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
                        await self.publish_quote(original, channel, count, existing=quote)
                        return
                if allow_create and count >= MIN_REACTIONS:
                    quote = await self.publish_quote(original, channel, count)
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
