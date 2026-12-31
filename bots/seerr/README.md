# seerr

A slim-m bot for a Seerr (Jellyseerr) instance: it announces new, approved, declined and available requests, lets members request titles with buttons, and lets trusted members approve or decline from the channel.

```bash
pip install -r requirements.txt
SLIMM_URL=https://your.space \
SLIMM_BOT_TOKEN=slimbot_... \
SLIMM_CHANNELS=<channel-uuid> \
SEERR_URL=http://jellyseerr:5055 \
SEERR_API_KEY=... \
python3 bot.py
```

Shared code lives in `../arrkit`; a copy of this bot needs it alongside.
Built on the `slimbots` `Bot` framework - see `../../docs/framework.md`.
`SLIMM_CHANNELS` names exactly one channel: announcements land there and the commands are answered there.
`!request` and `!requests` also work in the private chat with the bot, for members who can write in that channel.
Linking or unlinking another member stays in the channel.

## Commands

- `!request <title>` searches movies and shows, leaves out what is already requested or available, and opens a button chooser.
  Only the member who ran the command can press its buttons, and the chooser expires after five minutes.
  A show is requested with all seasons.
- `!requests` lists the requests waiting for approval.
- `!request link` links your own account with Jellyfin Quick Connect, when `JELLYFIN_URL` is set.
- `!request unlink` removes your own link.
- `!request notify on` and `!request notify off` turn the private "ready to watch" message on or off; it is on by default.
- `!request account` shows which Seerr user you are linked to and whether private messages are on.
- `!request link @member <seerr username>` and `!request unlink @member` manage links, and only a member holding the approver permission (below) can use them.

A request is filed as the member's linked Seerr user, so Seerr's own permissions, quotas and auto-approve rules apply to them.
The bot sends it as that user (the `X-API-User` header), so their own approval rules apply.
A deleted account's link is removed.
An approver may link any Seerr account, an admin one included, which is how the owner gets their requests auto-approved.
Without `JELLYFIN_URL` members cannot link themselves, so nobody can file requests as someone else.
One Seerr user links to at most one member.
An unlinked member is told to type `!request link` when `JELLYFIN_URL` is set and to ask an approver otherwise, unless `SEERR_DEFAULT_USER_ID` names a Seerr user to file their requests as.

## Linking yourself

`!request link` asks Jellyfin for a Quick Connect code and sends it to you in a private message.
Enter it in Jellyfin (user menu, Quick Connect) within 5 minutes.
The bot learns your Jellyfin user id, signs that session out at once, and links the Seerr user with the same Jellyfin id.
It stores and logs neither the secret nor the access token.
A Seerr user already linked to another member is refused, and an approver has to sort it out.
A Seerr account that can manage requests, users or settings is linked only by an approver, or by its owner when they are an approver themselves.
`!request unlink`, or a restart of the bot, ends a wait; ask for a new code.
Quick Connect must be turned on in Jellyfin, and you must have signed in to Seerr with that account before.
Only enter a code you asked for yourself: whoever asked for a code is the one who gets linked.

## Private messages

When a requested title becomes available, every linked requester gets one private message.
A show that becomes partly available first gets a message for that too.
A season requested for a show that is already there gets its own message once it has arrived.
It makes no difference whether the request was made in Seerr itself or with the bot.
It is sent apart from the channel post and retried at the next poll when the server limits it.
A message the server refuses, such as to a member who blocked the bot, is dropped with a log line.
A first start sends none, and neither does an update for titles already announced in the channel.

## Approve and decline

A new pending request is posted with Approve and Decline buttons.
Pressing one, and running the link commands, needs the slim-m permission named by `SEERR_APPROVER_PERMISSION` (default `MANAGE_SERVER`; administrators pass every check).
The bot asks the server whether the member holds it in that channel, so it needs no permission of its own for this, and refuses when it gets no answer.
The decision is made with the bot's Seerr key, so Seerr records the bot's account as the decider and the post names the member who pressed.

## Announcements

The bot polls the most recently modified requests every `SEERR_POLL_SECONDS` (default 60).
A cold start marks everything already there as announced, so the backlog is never posted.

Repeats are dropped by a key per state, not per poll:

- **Requested** once per request, and **Approved** or **Declined** once per request.
  A request first seen already decided is one post.
  A decision made with the buttons is not announced a second time.
- **Available** and **Partly available** once per title, listing every requester of it, however many requests there were.

A poll where a send fails retries next cycle; what already landed is remembered.

## Configuration

| Variable | Meaning |
| --- | --- |
| `SEERR_URL` | Seerr's base URL. Plaintext is accepted only for loopback or a bare docker service name that resolves to a Docker bridge address; anything else must be https. |
| `SEERR_API_KEY` | The key from Settings, General. It goes in an `X-Api-Key` header and is never logged. |
| `SEERR_POLL_SECONDS` | Poll interval, default 60, at least 15. |
| `SEERR_ALLOW_HTTP` | `1` allows a plaintext `http` URL to a host on your own network (every address it resolves to is private); a public host still needs https. Default off. |
| `SEERR_APPROVER_PERMISSION` | The slim-m permission that may approve and decline, default `MANAGE_SERVER`. |
| `SEERR_DEFAULT_USER_ID` | Optional Seerr user id to request as for members who have not linked. |
| `SEERR_PUBLIC_URL` | Optional address of Seerr that members can open; private messages then link to the title. `SEERR_URL` is never shown. |
| `JELLYFIN_URL` | Optional Jellyfin base URL for `!request link`, with the same plaintext rules as `SEERR_URL`. No Jellyfin API key is needed. |
| `JELLYFIN_ALLOW_HTTP` | `1` allows a plaintext `http` `JELLYFIN_URL` on your own network. Default off. |
