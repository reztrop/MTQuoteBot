# Moon Turtle Quote Bot

Messages receiving at least three 🟢 reactions are copied into the configured quotes channel. The author links back to the original message, and the footer tracks green reactions as they are added, removed, or cleared. Published quotes remain in the channel when their reaction count falls below three.

## Setup

Use Python 3.9 or later. Create the environment with `python3 -m venv venv`, then install dependencies with `venv/bin/python -m pip install -r requirements.txt`.

Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN`. Keep this file private: on Linux, its owner should be the bot service account and its permissions should be `600`. Start the bot with `bash start.sh`; `PYTHON_BIN` can select a different Python environment.

Set `QUOTES_CHANNEL_ID` in `quote_bot.py` for the destination channel. Enable Message Content Intent in the Discord Developer Portal. The bot needs access to source messages and the quotes channel, Read Message History, Send Messages, and Embed Links.

## Persistent tracking

Quote IDs are stored in `data/quotes.sqlite3`. `QUOTE_STATE_DB` can specify a different location. Preserve this database during deployments and backups. It contains message IDs, not the Discord token or message bodies.

At startup, the bot imports its existing quote posts by reading their original-message links. Later startups scan posts newer than the previous successful history scan. Recovery finishes before reactions are processed, including recovery of a post sent just before an interrupted database write. Existing duplicate posts are retained, with the first discovered post used for future updates.

Only one bot process should use a given Discord token and tracking database. Per-message locks serialize quote creation and updates within that process. A restart retains saved quote IDs. Deleting the database triggers a new history import; removing historical links limits which old posts can be recovered.

## VPS operations

The deployment uses `/opt/discord-bots/mtquotebot` and the `mtquotebot.service` systemd unit under the `discordbots` account. Check it with `systemctl status mtquotebot` and inspect logs with `journalctl -u mtquotebot`.

After deploying a tested revision, restart with `systemctl restart mtquotebot`. Verify the journal reports a successful Discord connection and `Quote tracking ready`. Back up the database before a rollback. The public repository can be fetched without a GitHub personal access token.

Run the regression suite with `venv/bin/python -m unittest discover -s tests -v`. The tests use temporary databases and mocked Discord operations; they send no Discord messages.
