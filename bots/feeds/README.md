# feeds

A slim-m bot that follows RSS, Atom, YouTube, Reddit, Mastodon and Forgejo/Gitea release feeds and posts each new item into a channel as an embed.
It generalizes the poll loop in `bots/github-releases` to any number of feeds chosen from chat.

Needs `slim-m>=0.32.0`.
Built on the `slimbots` `Bot` framework - see `../../docs/framework.md`.
It keeps its state in its own sqlite file (`SLIMM_DB_PATH`, default `feeds.db`).
It fetches through the library's `JsonService` and parses with the standard library (`xml.etree`), so there is no feed-parser dependency to pin.

```bash
pip install -r requirements.txt
SLIMM_URL=https://your.space \
SLIMM_BOT_TOKEN=slimbot_... \
python3 bot.py
```

The bot needs `VIEW_CHANNEL` and `SEND_MESSAGES` in each channel it posts to.
It does not use `SLIMM_CHANNELS`: a feed posts to the channel where it was added.

## Commands

Changing feeds needs Manage Server; `list` is open to everyone and shows only the feeds of the channel it runs in.
A refusal is a private reply.

| Command | What it does |
| --- | --- |
| `!feed add <url or @name> [keywords]` | follow a feed or a YouTube channel in this channel, optionally with a keyword filter |
| `!feed list` | this channel's feeds with their interval, filter and, if one keeps failing, the last error |
| `!feed list all` | every channel's feeds, as a private reply; needs Manage Server |
| `!feed remove <id>` | stop following it and forget what was posted |
| (channel deleted) | its feeds are removed with it |
| `!feed filter <id> <keywords\|off>` | set or clear the filter |
| `!feed interval <id> <duration>` | how often to check, such as `30m`, `2h` or `1d` |
| `!feed ping <id> <role\|off>` | mention one role when something new posts |

### What `add` accepts

- RSS 2.0, RSS 1.0 (RDF) and Atom URLs, used as given.
- YouTube: `youtube.com/@name`, `/c/...`, `/user/...`, `/channel/UC...` (with or without `/videos` and the like), or a plain `@name`.
  A plain `@name` always means YouTube; for a Mastodon account paste its full address.
  Unless the address already has the id, the bot reads the channel page to find it.
  If YouTube answers with a consent page or a page it cannot read, the refusal says how to add the channel by its id.
- Reddit: `reddit.com/r/<name>` or `/user/<name>` gets `/.rss`.
- Mastodon: `https://host/@name` gets `.rss`.
- Forgejo, Gitea and GitHub: `https://host/<owner>/<repo>/releases` becomes `releases.rss` (`releases.atom` on github.com).
- Anything else is fetched as is, so any URL that already serves a feed works.
  Autodiscovery from an HTML page is not done.

### Keyword filters

Terms are comma separated and matched case-insensitively against the title and summary.
An item posts when it matches any plain term; a term starting with `-` excludes, so `rust, -sponsored` means "rust, but not sponsored".
Items skipped by a filter are still recorded as seen, so clearing the filter later does not backfill them.

## When it posts

- First add posts only the latest item (if it passes the filter) and records the rest of the feed as seen, so adding a feed confirms it works without flooding the channel.
- A YouTube video posts as `new from <channel>: <title>` and its link, so the app shows its own card with the still picture and a play button.
  The card needs `SLIMM_LINK_PREVIEWS=true` on the server; without it the post is the title and link.
  A premiere or a renamed video keeps its id, so it posts once.
  Shorts are posted like any other video.
- After that, new items post oldest first, at most `FEEDS_MAX_POSTS_PER_POLL` (5) per check.
  Anything beyond that cap is marked seen and dropped rather than trickled out later; `0` posts nothing after the first item.
- If the first post is refused, the next check posts that one latest item, not a batch.
- Dedupe is by the entry's guid or id, falling back to its link, then its title, kept in `SLIMM_DB_PATH` (the newest 1000 per feed).
  A restart never reposts, and a send keeps a stable message id as well.
- Every other post is an embed with the title, link, a summary of at most 300 characters, the feed's own title as the footer and the entry date.
  The message text is the title alone, with any `@` escaped; the link stays on the card, so a handle in it (a Mastodon or Medium URL) mentions no one.
- A refused post (for example the bot lost `SEND_MESSAGES`) is retried on the next check and the feed shows the error in `list`.

## Pings

`!feed ping <id> <role>` mentions that role on the first new item of each check, and nothing else in the post can mention anyone.
Type the role's name without `@` to set it without pinging it there and then.
It needs Manage Server, and you must be able to mention the role yourself (it is mentionable, or you hold Mention Everyone).
The bot can only check a role by name if it may read the role list (Manage Roles or View Moderation History); without that, only someone with Mention Everyone can set a ping.
For the ping to notify, the role must be mentionable or the bot must hold Mention Everyone.
The role is remembered by name, so set it again after renaming it.

## Talking to feeds

- Conditional GET: the stored `ETag` and `Last-Modified` are sent back, and a 304 counts as a healthy check.
- Each feed has its own interval: a new one gets `FEEDS_DEFAULT_INTERVAL` (30m), a YouTube one 10m, never under `FEEDS_MIN_INTERVAL` (10m).
  Feeds added earlier keep theirs; change it with `!feed interval`.
- 20 second timeout, 2 MB body cap, and a body with a DOCTYPE or entity declaration is refused (no entity expansion).
- A bad or empty feed, a timeout, an HTTP error or a body that is not XML is recorded against that feed and never stops the loop.
  After 3 failed checks in a row `list` marks the feed FAILING with the last error, and checks back off up to 6 times the interval.
  It recovers on its own at the first good check; nothing is removed automatically.
- Hosts that do not resolve to a public address are refused, redirects included, so a member cannot point the bot at your LAN.
  Set `FEEDS_ALLOW_PRIVATE=1` to follow a feed on a private network, such as a Forgejo on the same host.
  The bot connects to the addresses it checked, so a name cannot change its answer in between.
- `list` shows only the host of each URL, since a private feed's URL often carries a secret.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `FEEDS_MIN_INTERVAL` | `600` | shortest per-feed interval, seconds, at least 60 |
| `FEEDS_DEFAULT_INTERVAL` | `1800` | interval given to a new feed, seconds |
| `FEEDS_MAX` | `50` | feeds the bot will follow in total |
| `FEEDS_MAX_POSTS_PER_POLL` | `5` | most items posted from one feed per check |
| `FEEDS_TICK_SECONDS` | `60` | how often the loop looks for feeds that are due |
| `FEEDS_ALLOW_PRIVATE` | off | allow feeds on private addresses |

## What it deliberately does not do

- No HTML autodiscovery, no per-feed channel moves (remove and add again).
- No pictures of its own; only text and a link.
- No automatic removal of dead feeds; only a deleted channel takes its feeds with it.
- No catch-up of items older than the cap after a long outage.

## Tests

```bash
cd bots/feeds
PYTHONPATH=../../slimbots python3 test_bot.py
PYTHONPATH=../../slimbots python3 test_parse.py
PYTHONPATH=../../slimbots python3 test_youtube.py
```
