# From "I want a bot" to "it is running"

A bot is an ordinary program that holds a token.
Nothing here installs it for you, and nothing in this repo vouches for it: you read the code, you run it, you decide who gets the token.

## 1. Pick a starting point

Read [`docs/framework.md`](framework.md) once, then copy the closest template.
If none is close, copy [`bots/_template`](../bots/_template/): it builds, runs and passes every gate as it is.

```bash
cp -r bots/_template bots/mybot
```

Keep your own bot in your own repository if it is not meant to be maintained here; the copy does not need to live in this one.

## 2. Make the account and the token

An admin opens Space settings, then Bots, and creates a bot.
The token is shown once, so put it straight into the secret store you will run the bot from.
If it is lost, "Re-issue token" on the bot makes a new one and ends the old one.
Treat it as a password: a bot is a member of the Space, and whoever holds the token acts as that member.

A `401` from the server means the token was revoked or re-issued.
The framework ends with exit code 77 rather than trying again: a restart does not help, a new token does.
Under systemd, `RestartPreventExitStatus=77` leaves such a bot stopped; Docker's restart rules treat every error alike and start it again.

## 3. Give it the permissions it needs, and no more

Bots may hold any permission, but grant only what the commands use.
A bot that posts needs `VIEW_CHANNEL` and `SEND_MESSAGES` in its channel.
Moderation commands need the matching permission on the bot as well as on the person typing them.
A bot that lacks one should say which, in a reply, instead of failing silently; the templates show how.

## 4. Choose the channel

Set `SLIMM_CHANNELS` to a comma-separated list of channel ids to confine the bot to them.
With one id, `bot.channel` is that channel, which is the usual shape for a bot that posts to one place.
Develop in a private channel that holds only you and the bot.

## 5. Settings

The bot's own settings are environment variables read through `bot.setting(name, default, type=...)`.
A number that has limits takes `minimum=` and `maximum=`; whatever is missing or wrong is named in one message when the bot starts.
`SLIMM_URL` and `SLIMM_BOT_TOKEN` are read by `Bot` itself.
`SLIMM_DB_PATH` moves the sqlite file if your bot keeps state.

## 6. Test before you connect

```bash
cd bots/mybot
PYTHONPATH=../../slimbots python3 test_bot.py
```

The tests use `FakeAsyncClient`, so no server is involved.
Then run the bot against a real Space in the private channel and use each command once, including a bad input.
`scripts/smoke_bot.py` automates that with a manifest under `scripts/smoke/`; see `scripts/smoke/README.md`.

## 7. Run it

Anywhere that can reach your Space over HTTPS and a websocket: a shell, a systemd unit, or a container.
Use the Space's public https address, also when the bot runs on the same machine: the library sends a token over plain http only to the machine itself, and inside a container `localhost` is the container.

For a container, build a small image, so that it starts at once and does not install packages again each time.
Put this beside `bot.py` as `Dockerfile`, with your bot's name for `mybot`:

```dockerfile
FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home bot && install -d -o bot -g bot /data
WORKDIR /bots/mybot
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PYTHONUNBUFFERED=1 SLIMM_DB_PATH=/data/mybot.db SLIMM_CURSOR_DB=/data/cursor.db
USER bot
CMD ["python", "bot.py"]
```

And this as `.dockerignore`, or `COPY . .` puts your token and your database into the image:

```text
**/.env*
**/*.db*
**/*.pem
**/*.key
```

And this as `compose.yaml`:

```yaml
services:
  mybot:
    build: .
    restart: unless-stopped
    environment:
      SLIMM_URL: https://your.space
      SLIMM_BOT_TOKEN: ${MYBOT_TOKEN}
    volumes: ["mybot:/data"]
    read_only: true
    tmpfs: ["/tmp"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
volumes:
  mybot:
```

`docker compose up -d --build` starts it and `docker compose logs -f` shows what it says.
The bot runs as an ordinary user and can write only to `/data`, where it keeps its database.
Put the token in an `.env` file (`MYBOT_TOKEN=slimbot_...`) or your orchestrator's secret store, not in the compose file you commit; keep `.env` out of git as well.

The bots of this repo have ready images; the [README](../README.md#add-one-of-these-bots) shows how to run one.

## 8. Contributing it here

Only if you want the project to maintain it as an example.
Follow [`docs/shipping-a-bot.md`](shipping-a-bot.md).
Being in this repo is not an endorsement; see the README.
