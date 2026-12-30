# pelican

A slim-m bot that lists and controls game servers on a [Pelican](https://pelican.dev) panel.
It uses the panel's Client API with one API key.
Built on the `slimbots` `Bot` framework - see `../../docs/framework.md`.

```bash
pip install -r requirements.txt
SLIMM_URL=https://your.space \
SLIMM_BOT_TOKEN=slimbot_... \
PELICAN_URL=https://panel.example \
PELICAN_API_KEY=ptlc_... \
PELICAN_LOG_CHANNEL=<channel-uuid> \
python3 bot.py
```

## Commands

- `!servers` - every allowed server with its state, CPU and RAM.
- `!server <name>` - one server in detail: node, disk, uptime, network totals.
  `<name>` is a server name or its short identifier, in any case, or a fragment of one name if that is unambiguous.
- `!start <name>`, `!stop <name>`, `!restart <name>` - power actions, control role only.
  `!stop` and `!restart` ask for a yes/no first.

Every power action posts one line to `PELICAN_LOG_CHANNEL` (who, which server, which signal) before it is sent.
If that line cannot be posted, the action is not sent.
With no log channel configured, the power commands are off.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PELICAN_URL` | required | Panel base URL. Must be `https`. |
| `PELICAN_API_KEY` | required | A Client API key (an account key, `ptlc_...`). |
| `PELICAN_ALLOW_HTTP` | off | `1` allows an `http` URL, for a panel on a trusted LAN only; a host that resolves to a public address is still refused. |
| `PELICAN_SERVERS` | all | Comma-separated server names or identifiers the bot may show and control. |
| `PELICAN_CONTROL_ROLE` | none | A role id whose holders may use the power commands. |
| `PELICAN_CONTROL_PERMISSION` | `MANAGE_SERVER` | A `slimbots` permission name that also grants control. `ADMINISTRATOR` always passes. |
| `PELICAN_LOG_CHANNEL` | none | Channel id for the power-action log. |
| `PELICAN_STATUS_CHANNEL` | none | Channel id for the status message. Unset means no status message. |
| `PELICAN_STATUS_INTERVAL` | `60` | Seconds between status refreshes, never below 30. |

The key is only ever sent as the `Authorization` header to `PELICAN_URL`.
It is not logged, and error replies never contain it.
Redirects from the panel are not followed, so the header cannot be replayed elsewhere.
Use an API key whose account owns or is a subuser of just the servers you want controlled, and keep `PELICAN_SERVERS` as a second fence.

## As a connector

`connector.json` is this bot's slim-m connector manifest: installed from the Dock, it asks only to view channels and send messages, and the Dock shows its settings as a form.
The admin copies the token the install shows once, and runs the bot with it:

```bash
SLIMM_URL=https://your.space SLIMM_BOT_TOKEN=slimbot_... SLIMM_CONNECTOR=1 python3 bot.py
```

Each `PELICAN_*` setting is then read from the Dock (`pelican_url` for `PELICAN_URL`), and the environment only fills what the Dock leaves empty.
`PELICAN_CONTROL_PERMISSION` stays an environment setting.
Settings are read at start, so restart the bot after changing one.
This file is the source of truth for the manifest: the Dock installs a copy published as `modules/pelican/manifest.json` in [slim-addons](https://github.com/Slim-m-org/slim-addons), and its CI fails when the copy drifts.
After changing `connector.json`, copy it there and bump `version` in both it and slim-addons' `index.json`.

It also declares a `/servers` command and a Game servers panel, gated on its "See game servers" permission, which an admin gives to roles in the Dock.
`/servers` answers the same list as `!servers`, and the panel draws one row per server with its state, CPU and RAM, refreshing every 30 seconds while it is open.
In connector mode the `!` commands are not published to the composer's list, though typing them still works.
There `!servers` and `!server` are for members with control; everyone else uses `/servers` and the panel.

## The status message

The message id is stored in a small `pelican.db` (`SLIMM_DB_PATH`), starting from an id derived from the channel id, so a restart finds and edits the same message.
If someone deletes the message, the next change posts a new one under a fresh id and remembers it.
It is edited only when the text changed.
While the panel does not answer, the message says so and since when, in place of old states.
The panel caches resource stats for about 20 seconds, so an interval under that shows the same numbers.

## What it deliberately does not do

- **Player counts.** The Client API does not expose them; they come from the game's own query protocol, which differs per game.
- **Console or `kill`.** No console websocket and no `kill` signal, only start, stop and restart.
- **Announce up/down transitions.** The status message shows the state; it does not post a new message when one changes.
- **Store anything.** The only thing it keeps is the status message's id; the rest lives in the panel and that message.
