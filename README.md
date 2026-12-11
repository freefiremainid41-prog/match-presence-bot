# Match Presence Bot (Render)

One Discord message per room. It lists **only** players running this EXE,
split into `TEAM 1` â†’ `VS` â†’ `TEAM 2`.

## What the EXE sends

`POST /presence` with:

- `local_uid`, `local_name`, `keyauth_user`
- `team` / `team_known` (legacy boolean side)
- `team_index` (raw `Player.TeamIndex`) and `team_mode`
- `match_key`, `room_id`, `match_id`, `service_room_id`
- `nearby[]` â€” in-game entities seen by this client (`uid`, `name`,
  `team_index`). Used only to confirm/merge the same match and fix team sides;
  the bot never lists these names.

## Message shape

```
Mode: Custom Room
Detected: 2

TEAM 1
1. Name Â· UID: ... Â· Operator: ...

VS

TEAM 2
1. Name Â· UID: ... Â· Operator: ...
```

If every EXE user is on one side, there is a single `TEAM 1` block and no
`VS`. Different rooms produce different messages.

## Deploying

1. Replace the deployed `bot.py` with this folder's `bot.py`.
2. In Render â†’ your service â†’ **Manual Deploy â†’ Deploy latest commit**
   (or push the file to the repo Render watches).
3. Confirm the deploy:

   ```
   GET https://match-presence-bot.onrender.com/health
   ```

   It must report `"version": "2026-12-09-final-v7"`.

## Diagnosing a room

```
GET https://match-presence-bot.onrender.com/debug?key=room:123456789
```

Returns the tracked members (reported vs resolved team index) and the exact
plain text the bot would render. `GET /debug` with no key lists every live
room.

Environment variables: `BOT_TOKEN`, `CHANNEL_ID`, optional `GUILD_ID`,
`PORT`, `EMBED_TITLE`, `ACCENT_COLOR`.

Requirements: Python 3.10+ (`discord.py>=2.3.2`, `aiohttp>=3.9.0`).






