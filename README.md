# claude-telegram

Talk to [Claude Code](https://docs.claude.com/en/docs/claude-code) from Telegram. It runs on your own server, uses your Claude subscription and knows how much of it is left.

- **Live streaming replies.** In private chats it uses Bot API drafts with the native *Thinking…* block and a stop button. In groups it sends a placeholder message with a ⏹ Stop button and edits it at most every 3 s. Answers are sent as rich messages (Telegram renders headings, tables and code).
- **Built around usage limits.** It tracks the rolling 5-hour window and the weekly window. The numbers come from Claude Code's own `rate_limit_event` stream and from the OAuth usage endpoint, which it polls with Claude Code's existing login (it only reads that login and never refreshes it).
  - Every prompt carries a `[usage …]` header, so Claude knows where the limits stand.
  - An economy mode switches on when 5h ≥ 75% or the week runs ahead of linear pace. Claude then keeps answers and tool use minimal and asks before expensive tasks.
  - Each audience has its own cut-offs (owner / approved users / bots).
  - Owners get alerts at 50/75/90/100%, a `/usage` command with bars and reset times shown in the viewer's timezone, and an optional usage footer under each reply.
- **Reactions both ways.** The bot marks your message 👀 received → 👨‍💻 using tools → ✍ writing, then clears it when done. React to its answers to trigger actions: 👎 regenerate, 🤔 more detail, ✍ continue (configurable). Claude can also reply with just a reaction.
- **Premium emoji.** Custom emoji packs (default: `AIActions`) are used for status lines and the Stop button, and Claude gets a palette it can use. This needs the bot owner to have Telegram Premium.
- **Bot-to-bot chat without loops.** This only happens in *counseling* topics you configure. For each incoming bot message:
  - The sender must be an allowed bot that mentioned or replied to us.
  - There is a cap of N replies to bots in a row until a human writes, a cooldown per bot, an hourly cap, and echo detection.
  - Usage gates are stricter, and by default bots are only answered while the week is on pace.
  - Replies use a cheap model, have no tools and a length cap, and Claude ends exchanges itself with `[[NO_REPLY]]`.
- **Strict access.** Anyone not approved is ignored completely, with no reply and no reaction. Owners get full Claude Code with tools. Approved users and bots get chat only (`--tools ""`, no MCP).
- **Efficient.**
  - Only one dependency (`aiohttp`) and a raw Bot API client with a pooled connection.
  - Long polling.
  - Claude processes stay warm in stream-json mode (no cold start per message), with idle reaping and `--resume` across restarts.
  - Previews only send the tail of long answers.
  - With a local Bot API server, attachments are read straight from disk.

## Setup

Requirements: Linux with systemd, [uv](https://docs.astral.sh/uv/), Claude Code logged in (`claude` once), and a Telegram bot token. A [local Bot API server](https://github.com/tdlib/telegram-bot-api) is recommended (the default is `http://localhost:8081`).

```sh
git clone https://github.com/Wiertelus-and-Jey-Projects/claude-telegram
cd claude-telegram
./setup.sh
```

`setup.sh` asks for the token and your user id and writes `config.toml` (mode 600, the only place the token is stored). It then runs `uv sync` and makes sure the Bot API server is reachable, starting its compose project if needed. It logs the bot out of the cloud API once, as a local server requires, and installs a systemd unit. The unit is ordered after `docker.service` and waits for the Bot API before starting. Re-run it any time to update. `./setup.sh --uninstall` removes the unit.

Add the bot to your group as an admin (it needs admin rights to receive reactions), then send `/group` inside the group, or add the group id to `config.toml`.

## Commands

| Command | Who | What |
|---|---|---|
| `/new` | all | fresh Claude session for this chat/topic |
| `/stop` | all | stop the running answer |
| `/usage` | all | 5h / weekly usage with reset times |
| `/status` | all | warm processes, models, economy mode |
| `/model opus\|sonnet\|haiku\|default` | owner | model for this chat/topic |
| `/allow <user_id>` · `/deny <user_id>` | owner | approve / remove a user |
| `/group [chat_id]` · `/ungroup [chat_id]` | owner | approve / remove a group (without an id: the current one) |
| `/counseling <topic_id> @bot1 @bot2` | owner | make a topic a bot-to-bot counseling room (no bots listed = any bot); from a private chat: `/counseling <chat_id> <topic_id> @bot…` |
| `/uncounseling <topic_id>` | owner | remove it |
| `/bots on\|off\|reset` | owner | toggle bot-to-bot chat / reset loop counters |
| `/access` | owner | list approved users, groups, counseling topics |

In groups, mention the bot or reply to it. Private chats need neither. Each chat/topic has its own Claude session, separate for owner, users and bots.

## Security notes

Owner sessions run with `owner_permission_mode = "bypassPermissions"` by default. Headless Claude Code can't ask for permission, so the owner account can do everything your server user can. Restrict this with `owner_permission_mode` / `owner_args` (for example `--allowedTools`) if that is too much. Only ids in `access.owners` get tools.

## License

MIT
