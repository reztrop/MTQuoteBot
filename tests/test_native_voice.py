import io
import json
import unittest
from types import SimpleNamespace

import discord

from native_voice import native_voice_parameters


class NativeVoiceTests(unittest.TestCase):
    def setUp(self):
        self.attachment = SimpleNamespace(
            duration=2.75, waveform=bytes([0, 15, 128, 255]), content_type="audio/ogg"
        )
        self.stream = io.BytesIO(b"OggS-recording")
        self.audio = discord.File(self.stream, filename="voice-message.ogg")

    def tearDown(self):
        self.audio.close()
        self.stream.close()

    def payload(self):
        params = native_voice_parameters(self.audio, self.attachment, nonce="native-audio-1")
        payload = json.loads(next(part["value"] for part in params.multipart if part["name"] == "payload_json"))
        return params, payload

    def test_native_flag_and_original_metadata_are_preserved(self):
        params, payload = self.payload()
        self.assertTrue(discord.MessageFlags._from_value(payload["flags"]).voice)
        self.assertEqual(payload["attachments"][0]["duration_secs"], 2.75)
        self.assertEqual(payload["attachments"][0]["waveform"], "AA+A/w==")
        self.assertNotIn("embeds", payload)
        self.assertNotIn("content", payload)
        self.assertEqual(len(payload["attachments"]), 1)

    def test_upload_keeps_audio_bytes_and_content_type(self):
        params, payload = self.payload()
        upload = next(part for part in params.multipart if part["name"] == "files[0]")
        self.assertEqual(upload["content_type"], "audio/ogg")
        self.assertEqual(upload["value"].read(), b"OggS-recording")
        self.assertEqual(payload["attachments"][0]["filename"], "voice-message.ogg")

    def test_native_upload_suppresses_mentions_and_uses_duplicate_protection(self):
        _, payload = self.payload()
        self.assertTrue(discord.MessageFlags._from_value(payload["flags"]).suppress_notifications)
        self.assertEqual(payload["allowed_mentions"]["parse"], [])
        self.assertEqual(payload["nonce"], "native-audio-1")
        self.assertTrue(payload["enforce_nonce"])

    def test_missing_waveform_is_rejected(self):
        self.attachment.waveform = None
        with self.assertRaises(ValueError):
            self.payload()

    def test_empty_duration_is_rejected(self):
        self.attachment.duration = 0
        with self.assertRaises(ValueError):
            self.payload()

    def test_non_audio_upload_is_rejected(self):
        self.attachment.content_type = "application/pdf"
        with self.assertRaises(ValueError):
            self.payload()


if __name__ == "__main__":
    unittest.main()
