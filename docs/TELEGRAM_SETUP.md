# Telegram bot setup

The parent operates LinKid entirely through a Telegram bot — sending photos /
video / voice to the kiosk, receiving the child's captures, and joining calls via
a one-tap link. You create the bot once with @BotFather, then point LinKid at it.

## 1. Create the bot (BotFather)

1. In Telegram, open a chat with **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot` and follow the prompts (a display name, then a unique
   username ending in `bot`).
3. BotFather replies with an **HTTP API token** like
   `123456789:AA<your-token-here>`. Keep it secret — it's the
   bot's password.

That's the only manual BotFather step. You do **not** need to set the command
list by hand — LinKid registers it for you (see below).

## 2. Connect LinKid to the bot

### Automated (recommended)

Run the helper **with the stack down** (it needs the bot's single poll
connection free):

```bash
scripts/telegram-setup.sh
```

It will:

1. Verify the token (`getMe`) and show you the bot's `@username`.
2. Ask you to message the bot, capture your **chat id**, show it for you to
   confirm, and write `TELEGRAM_PARENT_CHAT_ID` + `TELEGRAM_FIRST_RUN_PAIRING=false`
   into `server/.env`.

The slash-command menu (`/start`, `/status`, `/call`, `/whoami`, `/pair`) is
registered by the **server** on every boot, so you never set it by hand.

`scripts/setup.sh` offers to run this for you during initial setup.

> **Confirm the chat id when prompted.** Writing `TELEGRAM_PARENT_CHAT_ID` locks
> the bot to that chat. A wrong id (e.g. you captured someone else's message)
> would lock you out — the helper shows the id and who it came from before
> writing.

### Manual fallback

If you can't run the helper, you can let the bot adopt the first chat that
messages it:

1. In `server/.env`, set `TELEGRAM_BOT_TOKEN=<your token>` and
   `TELEGRAM_FIRST_RUN_PAIRING=true`.
2. `docker compose up -d`, then send any message to your bot.
3. Send `/whoami` — the bot replies with this chat's id.
4. Put that id in `TELEGRAM_PARENT_CHAT_ID`, set
   `TELEGRAM_FIRST_RUN_PAIRING=false`, and `docker compose up -d` again.

You can also get your numeric id from [@userinfobot](https://t.me/userinfobot).

## 3. Use it

Once the server is running and the parent chat is set:

- `/start` — help text and a persistent **📞 Call** button.
- `/status` — who's online and the last media exchanged.
- `/call` (or the button) — ring the kiosk; you get a one-tap link to join.
- `/pair kiosk|parent [label]` — mint a single-use device pairing link.
- `/whoami` — show this chat's id.

The command menu is re-registered automatically every time the server starts, so
it stays correct even if you skip the helper.

## Security notes

- The bot is **fail-closed**: with no parent chat configured and first-run
  pairing off, it ignores every message.
- Restrict who can use it with `TELEGRAM_ALLOWED_CHAT_IDS` (a comma-separated or
  JSON list) — see `server/.env.example`.
- To rotate a leaked token, use BotFather's `/revoke`, then update
  `TELEGRAM_BOT_TOKEN` and restart. See [`../SECURITY.md`](../SECURITY.md).
