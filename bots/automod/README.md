# automod

A slim-m bot: rules a moderator writes (message flood, links, listed words, mention spam) that act on a message instead of only logging it.
Every action is posted to a log channel when one is configured, and a timeout can be undone by a person with `!automod lift @member`.

Built on the `slimbots` `Bot` framework - see `../../docs/framework.md`.
It needs `slim-m>=0.32.0`.

```bash
pip install -r requirements.txt
SLIMM_URL=https://your.space \
SLIMM_BOT_TOKEN=slimbot_... \
AUTOMOD_FLOOD_MESSAGES=6 \
AUTOMOD_LOG_CHANNEL=general/modlog \
python3 bot.py
```

## Where this sits against the no-scanning decision

slim-m has no automated content or media scanning, so there is no image classification, no toxicity model, nothing that judges what a message means.
This bot does only what a moderator spelled out ahead of time: count messages, count mentions, compare a link's host against a list, match a word against a list.
That is a rule someone wrote and can read, not a scanner.
It is the reason every rule is off until you turn it on.

## Rules

Every rule is off by default.

- **flood**: `AUTOMOD_FLOOD_MESSAGES` (0 = off), `AUTOMOD_FLOOD_SECONDS` (default 10), `AUTOMOD_FLOOD_TIMEOUT` (default 300 seconds).
  More than N messages in M seconds deletes the message that tripped it and times the member out.
- **mention spam**: `AUTOMOD_MENTION_LIMIT` (0 = off), `AUTOMOD_MENTION_TIMEOUT` (default 300).
  More than N mentions in one message deletes it and times the member out.
  Mentions are counted with the library's reading of the server: every unescaped `@name`, even glued together like `@ann@bob`, and every `@[Role]`; code blocks and inline code are skipped.
- **links**: `AUTOMOD_LINK_POLICY` is `off` (default), `deny` (block listed domains) or `allow` (block every domain not listed), with `AUTOMOD_LINK_DOMAINS` as a comma-separated list.
  A link is found the way the app finds one, so `[x](https://host)`, `a,https://host` and `https://host.` count; an invisible character in a link or a listed word is ignored.
  A listed domain also covers its subdomains.
  A blocked message is deleted and the member is told why in the channel.
- **new-member links**: `AUTOMOD_NEW_MEMBER_LINK_HOURS` (0 = off).
  Any link from someone whose account is younger than N hours is deleted.
- **words**: `AUTOMOD_WORDS` (comma-separated words or phrases, whole words, case-insensitive), optionally limited with `AUTOMOD_WORD_CHANNELS` (channel names; a thread counts as the channel it hangs off).
  Punctuation and formatting do not hide a word, and `#chat` or `category/chat` both mean the channel `chat`.
  A hit deletes the message and says so in the channel.

`AUTOMOD_LOG_CHANNEL` is a `category/channel` path or a bare channel name.
With it unset, nothing is logged beyond the bot's own local counts.

The bot does not start with a setting that would leave a rule off without saying so: an unknown link policy, a deny list with no domains, an entry that is no domain, a number below zero, a timeout over 28 days.
A word channel that does not exist is named at start and by `!automod rules`.

An edited message is checked again against every rule except flood, so posting clean text and editing it afterwards does not get past a rule.

Commands: `!automod rules` (what is on), `!automod stats` (how often each rule fired), `!automod lift @member` (needs Kick Members, and the member's highest role must sit strictly below yours, as the server asks of a lift in the app).

## Permissions

The bot needs `MANAGE_MESSAGES` to delete someone else's message and `KICK_MEMBERS` to time a member out (the server's `PUT /members/{id}/timeout` requires it).
The server also refuses a timeout on a member whose permissions the bot's own do not contain, so an admin is never timed out by it.
When either is refused, the log line says which action failed and names the missing permission, rather than pretending it worked.
Anyone holding `MANAGE_MESSAGES` is exempt from every rule, as are the Space owner and other bots.
With only the two permissions above the bot cannot read the role table, so it reads each author's permissions from the server instead, reusing the answer for up to a minute or until that member's roles change.

## What this deliberately does not do

- **Remember across a restart.** Flood counters live in memory, so a restart forgives everyone.
  New-member status comes from the server's join time and survives restarts.
- **Punish after the fact.** A message posted while it was disconnected, up to a day old, is checked when it returns and removed, but nobody is timed out for it.
  Flood is not counted for those, an edit made while it was away is not seen, and a message that starts with the command prefix (`!`) is not looked at.
- **Look at attachments or embeds**, only the message text.
- **Ban or kick.** The strongest action is a timeout, which a human can lift.
