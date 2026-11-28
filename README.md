# Moon Turtle Quote Bot

Messages receiving at least three 🟢 reactions are copied into the configured quotes channel. The author links back to the original message, and the footer tracks green reactions as they are added, removed, or cleared. Published quotes remain in the channel when their reaction count falls below three.

## Voice quotes

Voice messages use the same three-reaction trigger. Each quote has a small green card with the author, source link, duration, and reaction count, followed by Discord's native waveform player. The original recording, duration, and waveform are preserved. Reaction changes edit the card; the native audio message stays in place.

The destination channel requires Attach Files and Send Voice Messages permissions. Recordings must fit the server's upload limit and include native duration and waveform metadata. If posting fails, the card links to the original and a later green-reaction change retries the player. A failed conversion retains an existing legacy quote.

The database tracks both message IDs and an upload nonce to recover interrupted uploads. Card/player creation is serialized to keep each pair together. Deleted players are recreated on a later reaction event. A history scan can rebuild native pairs if the database is lost. Recordings are held in memory during ordinary posting; migration backups also preserve recordings privately on the VPS.

To review legacy conversions, load the bot's `.env` and run `venv/bin/python migrate_voice_quotes.py`. Apply with `--apply` while `mtquotebot.service` is stopped. The script saves a private SQLite snapshot, recordings, original quote metadata, and a conversion report under `/var/backups/mtquotebot`. It verifies the new player before deleting the old quote. `--preview-state PATH` can adopt an approved preview pair. Review skipped sources in the report, then restart the service.

## Setup

Use Python 3.9 or later. Create the environment with `python3 -m venv venv`, then install dependencies with `venv/bin/python -m pip install -r requirements.txt`.

Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN`. Keep this file private: on Linux, its owner should be the bot service account and its permissions should be `600`. Start the bot with `bash start.sh`; `PYTHON_BIN` can select a different Python environment.

Set `QUOTES_CHANNEL_ID` in `quote_bot.py` for the destination channel. Enable Message Content Intent in the Discord Developer Portal. The bot needs access to source messages and the quotes channel, Read Message History, Send Messages, Embed Links, Attach Files, and Send Voice Messages. The current migration tool targets the deployed quotes channel.

## Persistent tracking

Quote IDs are stored in `data/quotes.sqlite3`. `QUOTE_STATE_DB` can specify a different location. Preserve this database during deployments and backups. It contains message IDs, upload nonces, and a history checkpoint; the Discord token and message bodies are kept outside this database.

At startup, the bot imports quote cards by reading their original-message links and associates native players with the preceding bot card. Later startups scan posts newer than the previous successful history scan. Recovery finishes before reactions are processed. Existing duplicate cards are retained, with the first discovered card used for future updates.

Only one bot process should use a given Discord token and tracking database. Per-message locks serialize quote creation and updates within that process. A restart retains saved quote IDs. Deleting the database triggers a new history import; removing historical links limits which old posts can be recovered.

## VPS operations

The deployment uses `/opt/discord-bots/mtquotebot` and the `mtquotebot.service` systemd unit under the `discordbots` account. Check it with `systemctl status mtquotebot` and inspect logs with `journalctl -u mtquotebot`.

After deploying a tested revision, restart with `systemctl restart mtquotebot`. Verify the journal reports a successful Discord connection and `Quote tracking ready`. Back up the database before a rollback. The public repository can be fetched without a GitHub personal access token.

Run the regression suite with `venv/bin/python -m unittest discover -s tests -v`. The tests use temporary databases and mocked Discord operations; they send no Discord messages.
