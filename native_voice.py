"""Prepare Discord's native voice-message upload payload."""

import base64
import json
import asyncio

import discord
from discord.http import handle_message_parameters


def native_voice_parameters(audio, attachment, *, nonce):
    """Preserve a recording's duration, waveform, and audio content type."""
    content_type = attachment.content_type or "audio/ogg"
    if not content_type.startswith("audio/"):
        raise ValueError("A native voice message requires an audio attachment")
    if attachment.duration is None or attachment.waveform is None:
        raise ValueError("A native voice message requires duration and waveform metadata")
    if attachment.duration <= 0 or not attachment.waveform:
        raise ValueError("Voice recording metadata is empty")
    params = handle_message_parameters(
        file=audio,
        flags=discord.MessageFlags(voice=True, suppress_notifications=True),
        nonce=nonce,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    payload_part = next(part for part in params.multipart if part["name"] == "payload_json")
    payload = json.loads(payload_part["value"])
    payload["attachments"][0].update(
        duration_secs=attachment.duration,
        waveform=base64.b64encode(attachment.waveform).decode("ascii"),
    )
    payload_part["value"] = json.dumps(payload)
    for part in params.multipart:
        if part["name"].startswith("files["):
            part["content_type"] = content_type
    return params


async def send_native_voice(channel, attachment, *, nonce):
    audio = await asyncio.wait_for(attachment.to_file(), timeout=30)
    try:
        with native_voice_parameters(audio, attachment, nonce=nonce) as params:
            data = await channel._state.http.send_message(channel.id, params=params)
        message = discord.Message(state=channel._state, channel=channel, data=data)
        if not message.flags.voice:
            raise RuntimeError("Discord returned a message without the native voice flag")
        return message
    finally:
        audio.close()
        audio.fp.close()
