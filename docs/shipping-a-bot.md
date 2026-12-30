# Shipping a bot

Every PR that changes something under `bots/<name>/` follows this list, and the PR template repeats it.
It exists because bots shipped green and broken: `rtc.AudioEncoding` called an API the real livekit lacks, `!watch some movie` saw only "some" because of postponed annotations, and an automod PR had conditions that were always false.
A fake or a unit test passing is not evidence that the bot works.

Passes 2 to 5 are done by a reviewer other than the author (a subagent or the owner), and their findings are linked from the PR.
The release itself stays with the main session.

## 1. Requirements traced to the card

- Link the Planka card and copy its acceptance criteria into the PR body, each with the test or transcript line that proves it.
- Check the repo rules: one-line plain comments, short docstrings, no em dash, no emoji, bots are full principals, no bot-specific code in slim-m core.
- Anything the card asked for and the PR skips is listed as skipped, with the reason.

## 2. Tests in CI

- The bot has `test_bot.py` and it runs in the `bot-templates` job.
- A regression test fails on the old code before the fix goes in.
- A bot that touches voice is covered by the real-livekit job (`slimbots/tests_livekit`), not only the fake; a new `rtc.<X>` the bot relies on is added to the conformance test.
- `pyright` is no worse than main.

## 3. In-app test against a live deployment

- Run `scripts/smoke_bot.py <bot>` (or drive it by hand) against a real server, in a private channel that holds only the tester and the bot.
- Every documented command has a step in `scripts/smoke/<bot>.json`, including one bad-input case each. `scripts/tests/test_smoke_coverage.py` fails a PR when a bot has no manifest and no reason in `scripts/smoke/exempt.json`, or registers a command its manifest never types.
- `scripts/smoke_all.py --base-url <a fresh server>` runs every manifest against a throwaway server, one new bot and channel each; the weekly `smoke` workflow does that against the published server image and fails on drift.
- Attach the transcript file or a screenshot to the PR.
- Clean up after: delete the channel and messages, revoke any token minted for the test.
- Voice bots need a real LiveKit reachable from where the script runs.

## 4. Code review and adversarial pass

Code review: the diff read for correctness, security, performance, and test quality.

Adversarial pass, told to break it, at least:

- **Abuse**: hostile or oversized input, unicode, markdown or mention injection into replies, a command typed by a bot, two invokers at once.
- **Permissions**: the bot lacking a permission it needs (the reply names what is missing), the invoker lacking one the command requires, the command typed in a channel the bot cannot see.
- **Rate limits and cost**: a loop or spammed command cannot flood the channel, the server, or an outside API; cooldowns exist where they should.
- **Secrets**: no token, key, or private URL in a log line, a reply, an error message, or a committed file.
- **Private words**: no log line quotes what a member typed or names a member; a channel, a number or the bot's own row is enough to find it again.

## 5. UI pass (any output members see)

- Look at the replies in the real client at desktop and phone width: formatting, line length, embeds, truncation, command hints, error replies.
- Errors read as a sentence a member can act on, not a traceback or an API status.

## 6. Rollout

- Library change: bump `slimbots/pyproject.toml`, add an entry to `slimbots/CHANGELOG.md`, publish to PyPI.
- Publish by creating a GitHub release for the tag `v<version>` on a commit on `main`.
  The `publish` workflow runs the whole `test` workflow first.
  It refuses a tag that is not `v` plus the version in `pyproject.toml`, and a commit that is not on `main`.
- Each bot's `requirements.txt` pins `slim-m>=` the release that provides every library feature it uses.
- The same workflow then builds and signs the images (see Images below), so a release is one press.
- Raise `version` in `bots/catalogue.json` with the library's minor, and the tag in the README's example.
- Deploy: set the new version in the compose file that runs the bots, pull, and start them again.
- Check the deployed bot answers once after the rollout; a merged change is not a deployed one.

## Images

Every bot folder with a `bot.py` gets the image `ghcr.io/slim-m-org/slim-bots/<bot>:<version>` for amd64 and arm64, without being listed anywhere; `NO_IMAGE` in `scripts/bot_images.py` names the few that get none.
All of them come from [`docker/bot.Dockerfile`](../docker/bot.Dockerfile), and a bot's own files are the last layer, so a machine with several bots stores the rest once.

- A bot that needs more than the library is built on another stage: `pictures` (Pillow, OpenCV, anthropic), `call` (livekit), `film` (livekit and ffmpeg) or `arr` (arrkit).
  Name it in `STAGES`; `scripts/tests/test_bot_images.py` fails when `requirements.txt` asks for a package the stage lacks.
- The packages come from locked lists with hashes: `docker/base.lock.txt`, `docker/voice.lock.txt` and `bot-templates-requirements.lock.txt`.
  The command that writes each one again stands at its top.
- The bot runs as uid 10001 and may write only to `/data` and `/tmp`; its database is `/data/<bot>.db`.
  Settings for a file of your own, such as a picture, need a mounted path.
- `docker ps` says `unhealthy` when a bot has not been connected for 90 seconds.
- A bot whose token was re-issued ends with exit code 77 and one line that says so; `docker inspect` shows the code.

To build and try one on your own machine:

```bash
python3 scripts/bot_images.py --only greeter > bake.json
docker buildx bake -f bake.json --load
docker run --rm --read-only --tmpfs /tmp --cap-drop ALL -v greeter:/data \
  -e SLIMM_URL=https://your.space -e SLIMM_BOT_TOKEN=slimbot_... slim-bots/greeter:dev
```

The `images` workflow builds two of them on a pull request that touches the image files, on both architectures, and pushes nothing.
`publish` calls it for a release once the library is on PyPI: each architecture is built on a machine of its own kind, the two are joined under `:<version>` and signed, and `:<major.minor>` moves last, when every bot is done.
To publish a release's images again, run it by hand from the tag itself (`gh workflow run images.yml --ref v0.32.0 -f tag=v0.32.0`): the signature names the ref it was started from, and people check for a release tag.

## The list the app offers

[`bots/catalogue.json`](../bots/catalogue.json) names the bots the slim-m app offers under Space settings, Bots.
A new bot goes into it, or into `LEFT_OUT` in `scripts/check_catalogue.py` with the reason why a form and a token are not enough to set it up.

- `permissions`: the least the bot needs, ticked for the person in the app.
- `settings`: `required` ones are asked for in the app, so everything the bot cannot start without, or is of no use without.
  `secret` hides what is typed, `example` is shown in the empty field, and `"kind": "channel"` makes it a channel to pick instead of an id to type.
- `next`: the one thing to do once it runs.

Name, summary, label and next are at most 12 words each, because the app shows them in one line.

## What CI checks for you

`scripts/check_bot_pr.py --base origin/main` runs in the `bot-checklist` job and fails a PR when a changed bot lacks `test_bot.py`, `README.md` or `requirements.txt`, or pins `slim-m` below the release that provides a library feature its source uses.
It is a heuristic: a table of feature names to first release in the script, matched against the bot's non-test source with comments and strings stripped.
It does not see features missing from the table, calls made through an alias, or a pin that is high enough but wrong for other reasons.
Add a row to the table when the library gains a feature.
`scripts/tests/test_check_bot_pr.py` fails when a minor in `slimbots/CHANGELOG.md` has neither a row nor a reason in `RELEASES_WITHOUT_A_FEATURE`.
Passes 1 and 3 to 6 are not machine-checked; the PR template is the only enforcement, and no CI step calls a model or needs an API key.

## What CI runs on every PR

- `bot-templates`: each bot's own `test_bot.py` and its other `test_*.py`, with no server involved.
- `bot-checklist`: `scripts/check_bot_pr.py` on the bots the PR changed, the tests for the checker, the smoke harness and `bots/_template`, and `scripts/check_hygiene.py`, which fails on an em dash, an emoji, or a plain comment longer than one line anywhere in the repo, and on a `print` in a bot (`bot.log` is for that).
  It also runs `scripts/check_catalogue.py`.
- `images`, only when the image files changed: builds greeter and jellyfin on amd64 and arm64 and starts both.
- `slimbots` and `typecheck`: the library's suite, docstring length and pyright.
- `python-floor`: compiles the library, every bot and the scripts under Python 3.11, the oldest version slimbots supports, since the other jobs run 3.12.

Every job has a timeout, and a new push to a PR cancels that PR's superseded run.

A new bot can start from `bots/_template`, whose own tests prove a copy passes all of the above.

The in-app smoke test (pass 3) is not part of the PR checks: the weekly `smoke` workflow runs every manifest against a fresh server, and the contributor still runs the changed bot and attaches the transcript.
