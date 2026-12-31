#!/usr/bin/env python3
"""bot-seerr: announces new, approved, declined and available requests, and answers `!request`; see README.md.
Split per docs/framework.md: this is the entry point, seerr_core.py holds the Seerr side, bots/arrkit the shared half."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arrkit import poller  # noqa: E402
from slimbots import Bot, Permissions  # noqa: E402

import approvals  # noqa: E402
import quick_connect  # noqa: E402
import ready_dms  # noqa: E402
import seerr_core  # noqa: E402

bot = Bot(prefix="!", one_channel=True, default_data_path="seerr.db", store_migrate=seerr_core.init_db)
seerr_core.configure(bot)
ready_dms.configure(bot)
quick_connect.configure(bot)
bot.load_extension("seerr_cog")
bot.button(prefix=approvals.ID_PREFIX)(approvals.on_decision_press)


@bot.event
async def on_member_deleted(frame):
    quick_connect.cancel(frame["user_id"])
    await bot.store.run(seerr_core.remove_link, frame["user_id"])
    await bot.store.run(ready_dms.forget, frame["user_id"])


async def send_post(post):
    """False when the channel takes no posts right now, so this one is for the next cycle."""
    assert bot.client is not None, "send_post runs only once connected"
    text = seerr_core.render_text(post)
    layout = approvals.buttons_for(post["request_id"]) if post["buttons"] else None
    return await bot.client.deliver(bot.channel, text, message_id=post["message_id"], components=layout)


async def poll_once():
    requests = await seerr_core.fetch_recent_requests()
    if await bot.store.run(seerr_core.bootstrap, requests):
        return
    await ready_dms.catch_up(bot)
    wanted = await bot.store.run(seerr_core.fresh_media, requests)
    infos = {pair: await seerr_core.media_details(*pair) for pair in wanted}
    def details(kind, tmdb_id):
        return infos[(kind, tmdb_id)]

    await bot.store.run(ready_dms.enqueue, requests, details)
    for post in await bot.store.run(seerr_core.plan_posts, requests, details):
        if not await send_post(post):
            break
        await bot.store.run(seerr_core.mark_announced, post["keys"])
    await ready_dms.flush(bot)


poller.install(bot, poll_once, seerr_core.SERVICE)


def setting_problem():
    return seerr_core.permission_problem(Permissions) or ready_dms.url_problem() or quick_connect.url_problem()


def main():
    poller.main(bot, seerr_core.SERVICE, setting_problem)


if __name__ == "__main__":
    main()
