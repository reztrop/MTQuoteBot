"""Plan or apply the conversion of legacy voice quotes to native pairs."""

import argparse
import asyncio
import base64
import datetime
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import discord

from quote_bot import QuoteBot, is_native_card, native_card, native_matches, original_ids, reaction_count, voice_attachment
from quote_store import QuoteStore


async def migrate(args):
    root = Path(__file__).resolve().parent
    database = Path(os.getenv("QUOTE_STATE_DB", str(root / "data/quotes.sqlite3")))
    token = os.environ["DISCORD_BOT_TOKEN"]
    if args.apply and subprocess.run(
        ["systemctl", "is-active", "--quiet", "mtquotebot.service"]
    ).returncode == 0:
        raise RuntimeError("Stop mtquotebot.service before applying a migration")
    with sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True) as read:
        records = read.execute("SELECT original_message_id, original_channel_id, quote_message_id FROM quotes").fetchall()
    backup = None
    if args.apply:
        os.umask(0o077)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = Path(args.backup_root) / ("native-" + stamp)
        backup.mkdir(parents=True, mode=0o700)
        backup.chmod(0o700)
        source = sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True)
        target = sqlite3.connect(backup / "quotes.sqlite3")
        source.backup(target)
        target.close()
        source.close()
    store = QuoteStore(database) if args.apply else None
    client = QuoteBot(store) if args.apply else discord.Client(intents=discord.Intents.none())
    report = {"backup": str(backup) if backup else None, "converted": [], "skipped": []}
    try:
        await client.login(token)
        channel = await client.fetch_channel(1440372391845953606)
        guild = await client.fetch_guild(channel.guild.id)
        channel.guild = guild
        member = await guild.fetch_member(client.user.id)
        permissions = channel.permissions_for(member)
        for key in ["send_messages", "embed_links", "attach_files", "send_voice_messages", "read_message_history"]:
            if not getattr(permissions, key):
                raise RuntimeError("Missing channel permission: " + key)
        history = {message.id: message async for message in channel.history(limit=None)}
        preview = json.loads(Path(args.preview_state).read_text()) if args.preview_state else {}
        planned = []
        originals = []
        for message_id, source_channel_id, quote_id in records:
            old = history.get(quote_id)
            if old is None or old.author.id != client.user.id or is_native_card(old):
                continue
            descriptions = "\n".join(embed.description or "" for embed in old.embeds)
            if "voice" not in descriptions.lower() and ".ogg" not in descriptions.lower() and ".opus" not in descriptions.lower():
                continue
            try:
                source_channel = await client.fetch_channel(source_channel_id)
                original = await source_channel.fetch_message(message_id)
            except discord.HTTPException as error:
                report["skipped"].append({"source_id": message_id, "reason": "source unavailable", "status": error.status})
                continue
            audio = voice_attachment(original)
            if not original.flags.voice or audio is None or not audio.duration or not audio.waveform:
                report["skipped"].append({"source_id": message_id, "reason": "native voice metadata unavailable"})
                continue
            try:
                original.author = await guild.fetch_member(original.author.id)
            except discord.HTTPException:
                pass
            planned.append({"source_id":message_id, "old_quote_id":quote_id,
                            "reuse_preview":preview.get("source_message_id") == message_id})
            if not args.apply:
                continue
            # Preserve the recording and prior message metadata before replacement.
            await audio.save(backup / (str(message_id) + ".ogg"))
            originals.append({"source_id":message_id, "quote_id":old.id, "content":old.content,
                              "embeds":[embed.to_dict() for embed in old.embeds],
                              "attachments":[{"id":a.id,"filename":a.filename,"size":a.size,"url":a.url} for a in old.attachments]})
            (backup / "original-quotes.json").write_text(json.dumps(originals, ensure_ascii=False, indent=2))
            if preview.get("source_message_id") == message_id:
                card = await channel.fetch_message(preview["card_id"])
                player = await channel.fetch_message(preview["voice_id"])
                if original_ids(card, client.user.id, guild.id) != (message_id, source_channel_id):
                    raise RuntimeError("Approved preview points to a different source")
                if not native_matches(player, audio):
                    raise RuntimeError("Approved preview audio differs from the source")
                await card.edit(embed=native_card(original, reaction_count(original)))
                store.save(message_id, source_channel_id, card.id)
                store.set_voice(message_id, player.id)
            else:
                card = await client.publish_native_quote(original, channel, reaction_count(original))
                voice_id = store.voice_id(message_id)
                if voice_id is None:
                    store.save(message_id, source_channel_id, old.id)
                    await card.delete()
                    raise RuntimeError("Native upload failed; the previous quote was retained")
                player = await channel.fetch_message(voice_id)
                if not native_matches(player, audio):
                    raise RuntimeError("Native audio validation failed")
            entry = {"source_id":message_id,"old_quote_id":old.id,"card_id":card.id,"voice_id":player.id,
                     "reused_preview":preview.get("source_message_id") == message_id,"old_deleted":False}
            report["converted"].append(entry)
            (backup / "conversion-report.json").write_text(json.dumps(report, indent=2))
            await old.delete()
            entry["old_deleted"] = True
            (backup / "conversion-report.json").write_text(json.dumps(report, indent=2))
        if args.apply and len(store.records()) != len(records):
            raise RuntimeError("The number of tracked quotes changed during migration")
        report["planned"] = planned
        report["tracked_quotes"] = len(records)
        if backup:
            (backup / "conversion-report.json").write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2), flush=True)
    finally:
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply the conversion after stopping the service")
    parser.add_argument("--preview-state", help="Adopt an approved native preview pair")
    parser.add_argument("--backup-root", default="/var/backups/mtquotebot")
    asyncio.run(migrate(parser.parse_args()))


if __name__ == "__main__":
    main()
