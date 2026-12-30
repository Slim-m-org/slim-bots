# slim-bots

Bots for [slim-m](https://github.com/Slim-m-org/slim-m).

Each directory is a working bot: run it as it is, or copy it as the start of your own.
A bot is an ordinary program holding a token, and it runs on your machine.
The protocol underneath all of it is documented in slim-m's
[`docs/bots/building-bots.md`](https://github.com/Slim-m-org/slim-m/blob/main/docs/bots/building-bots.md).

## Add one of these bots

You need a computer that stays on and has Docker, and the right to manage the Space.

1. In slim-m open Space settings, Bots, make a bot, and copy its token (shown once).
   Newer apps list these bots there and write the file below for you.
2. Put this into a new folder as `compose.yaml`, with your address and token:

```yaml
services:
  greeter:
    image: ghcr.io/slim-m-org/slim-bots/greeter:0.32
    restart: unless-stopped
    environment:
      SLIMM_URL: https://your.space
      SLIMM_BOT_TOKEN: slimbot_...
    volumes: ["greeter:/data"]
    read_only: true
    tmpfs: ["/tmp"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
volumes:
  greeter:
```

3. Run `docker compose up -d` there, and type `!welcome here` in the channel for the welcomes.

Every bot below except `_template`, `ping` and `arrkit` has such an image, for amd64 and arm64; its README lists the permissions and settings it needs.
`docker compose logs` shows what it says, `docker compose ps` whether it is connected, and `docker compose pull && docker compose up -d` updates it.

## Not a marketplace

These are bots the project writes and maintains itself.
There are ready images of them, signed by this repo's release workflow, and [`bots/catalogue.json`](bots/catalogue.json) is the list the app offers them from.
There is still no way to submit a bot, no rating, and no mark that means "approved".
A bot being listed says that it builds, that its tests pass and that the project keeps it working against slim-m, not that it is right for your Space.

You run the bot yourself, on your own machine; nobody here runs it for you or can see what it does.
It holds a long-lived credential in your Space, so give it only the permissions its README asks for, and treat the compose file like a password.
The signature shows that an image was built from a release tag of this repo and not swapped later:

```bash
cosign verify ghcr.io/slim-m-org/slim-bots/greeter:0.32 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github.com/Slim-m-org/slim-bots/\.github/workflows/images\.yml@refs/tags/v'
```

## Write your own

[`docs/getting-started.md`](docs/getting-started.md) goes from wanting a bot to having one running, and [`bots/_template`](bots/_template/) is the copy-me starting point.

## The library

[`slimbots/`](slimbots/) is a discord.py-shaped framework: a `Bot()` constructor, `@bot.command` with typed argument conversion, `ctx`, and a live `Space`/`Canvas` model (members/channels/roles, a channel's Voice Canvas).
See [`docs/framework.md`](docs/framework.md) for the whole shape, the built-in safeguards (bot-ignore, cooldowns, permission gates, lifecycle), and how config ownership, identity, command registration, and embeds work.
Every template here but `bots/ping` is built on it.

`bots/ping` stays free of it on purpose: it is the one template that shows
the whole protocol in a single file with nothing hidden behind an import.
If a future template looks inconsistent with that split, the split is
deliberate; see `bots/ping`'s own README before "fixing" it.

## The bots

All of them live under [`bots/`](bots/).

| Directory | What it is for |
| --- | --- |
| [`bots/_template`](bots/_template/) | Copy this to start a bot: a command, a button, a private reply and durable state, with tests that need no server. |
| [`bots/ping`](bots/ping/) | The smallest thing that connects and answers. Start here. |
| [`bots/greeter`](bots/greeter/) | Posts a welcome message when someone joins, the worked example for `on_member_join`. |
| [`bots/reminders`](bots/reminders/) | Durable state, recurring reminders, timezones, and a persisted cursor. |
| [`bots/roles`](bots/roles/) | Self-service roles driven by a command, with a real permission-gap diagnosis. |
| [`bots/canvas-board`](bots/canvas-board/) | Driving the Voice Canvas from outside the app. |
| [`bots/modlog`](bots/modlog/) | Watching moderation events, and what is missing when one is dropped. |
| [`bots/jellyfin`](bots/jellyfin/) | Polling an outside service (Jellyfin) instead of slim-m's own events, batching a library scan into one message instead of forty, and answering `!jellyfin search`/`recent`. |
| [`bots/casino`](bots/casino/) | A currency bot: daily chips, blackjack (double, split, surrender), coinflip, transfers, a leaderboard, and money kept safe under real concurrency. |
| [`bots/pelican`](bots/pelican/) | Watching and controlling an outside game-server panel (Pelican): a `!servers` status list, a status message edited in place, and role-gated, audit-logged power commands. |
| [`bots/automod`](bots/automod/) | Moderator-written rules (flood, links, words, mention spam) that delete and time out, log what they did, and stay off until configured. |
| [`bots/music`](bots/music/) | Playing audio into a voice call: a per-call queue fed from a Jellyfin music library or a direct stream URL, published as a microphone track. |
| [`bots/youtube`](bots/youtube/) | A synced watch party without streaming anything: the bot keeps the room's video, position and play state as the call's watch session, and every app plays the video in YouTube's own embed. |
| [`bots/sonarr`](bots/sonarr/) | Announcing grabbed, downloaded, upgraded and failed episodes from Sonarr's history with per-episode dedupe, plus `!sonarr search`/`add`/`queue`/`calendar` and a button chooser. |
| [`bots/radarr`](bots/radarr/) | The same for movies from Radarr, deduped by TMDB id so a replaced file never reposts. |
| [`bots/seerr`](bots/seerr/) | A request flow for Seerr: `!request` with a button chooser, announcements of requests and availability, and Approve/Decline buttons gated on a slim-m permission. |
| [`bots/starboard`](bots/starboard/) | Reposting a well-reacted message to a highlights channel, keeping it in sync as the count and the original change, and a weekly digest. |
| [`bots/github-releases`](bots/github-releases/) | Polling an outside service with an ETag, rate-limit backoff and a first-run-posts-nothing rule, to post each new GitHub release with its notes condensed to a short list. |
| [`bots/feeds`](bots/feeds/) | Following RSS, Atom, YouTube, Reddit, Mastodon and Forgejo release feeds into channels from chat commands, with YouTube channels by @name, per-feed intervals, keyword filters, role pings, conditional GET, dedupe in sqlite and failing feeds surfaced in `!feed list`. |
| [`bots/game-status`](bots/game-status/) | Asking game servers directly (Steam A2S, Minecraft ping, plain TCP) on a background loop, with timeouts per server, and one plain-text status message per channel edited in place and recreated if deleted. |
| [`bots/uptime-relay`](bots/uptime-relay/) | Taking Uptime Kuma, Grafana and Healthchecks webhooks on a small listener behind a shared secret, posting one alert per outage with Acknowledge and Silence buttons, and editing it with repeats and recovery. |
| [`bots/tickets`](bots/tickets/) | A support-ticket flow: an Open a ticket button makes a private restricted channel for the member and a staff role, staff Claim and Close it, and a transcript is kept in sqlite. |
| [`bots/deals`](bots/deals/) | Steam Deals: posting free-to-keep Steam games to one channel, deduped across restarts, and a daily Steam price watch (`!pricewatch <game name, link or app id> <price>`) that mentions the watcher in the channel when a game reaches their target. |
| [`bots/draw`](bots/draw/) | Drawing on a call's canvas: a model draws a prompt into free space, or a picture is traced, painted or pasted, with undo. |
| [`bots/events`](bots/events/) | Planning an evening with Going and Not going buttons, and reminding the people who said yes. |
| [`bots/memories`](bots/memories/) | Reading old messages of public channels page by page: a quote from this day in earlier years, and a monthly recap. |
| [`bots/warns`](bots/warns/) | Warnings per member kept in sqlite, with a timeout or a removal at a number moderators pick. |
| [`bots/cs2`](bots/cs2/) | Saying when members who linked their Steam account start Counter-Strike 2, and calling a group together. |
| [`bots/homelab`](bots/homelab/) | Status tiles on a canvas for Proxmox, Docker and Jellyfin, edited in place. |
| [`bots/minecraft`](bots/minecraft/) | Chat between a channel and a Minecraft server, through its log file and RCON. |
| [`bots/arrkit`](bots/arrkit/) | Not a bot: what `sonarr`, `radarr` and `seerr` share. |

Every bot's README says what it deliberately does not do. That section is
usually the more useful half.

## Running one from the source

Each directory has its own `requirements.txt` and its own README, but the shape
is the same:

```bash
cd bots/ping
pip install -r requirements.txt
SLIMM_URL=https://your.space SLIMM_BOT_TOKEN=slimbot_... python3 bot.py
```

An admin makes a bot's token in Space settings, Bots.
It is shown once; "Re-issue token" there makes a new one and ends the old one.
A `401` is final: the token was revoked or re-issued, so exit rather than retrying.

## Shipping a bot

Every bot PR follows [`docs/shipping-a-bot.md`](docs/shipping-a-bot.md), which also lists what CI checks for you: tests, an in-app test in a private channel (`scripts/smoke_bot.py`), review and adversarial passes, a UI pass, and a rollout step.

## Conventions

These are the same rules slim-m itself uses.
CI enforces the first two through `scripts/check_hygiene.py` (run it locally), and docstrings are capped at two lines by the `slimbots` suite:

- plain `#` comments are one line; put longer reasoning in a docstring or the README
- no em dash, and no emoji (a reaction emoji in data is written as a `\u` escape)
- Python 3 standard library where it will do the job

## Licence

[PolyForm Noncommercial 1.0.0](LICENSES/LicenseRef-PolyForm-Noncommercial-1.0.0.txt), the same terms as slim-m.
The templates are free to copy and adapt under those terms - noncommercial use, not "copy freely" without qualification.
The `icon.png` pictures are drawn from [Lucide](https://lucide.dev) glyphs, which are [ISC](LICENSES/ISC-lucide.txt).
