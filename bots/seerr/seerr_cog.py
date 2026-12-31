"""bot-seerr's `!request` and `!requests` commands; an extension, see docs/framework.md."""

from arrkit.guard import UNREACHABLE, Guard
from slimbots.chooser import Chooser, Pick
from slimbots.limits import require_len
from slimbots.web import ServiceUnreachable

import approvals
import quick_connect
import ready_dms
import seerr_core as core

GUARD = Guard(core.SERVICE)
CHOOSER = Chooser("seerrpick:", "request", lambda item: core.result_title(item)[:80], "request")
NAME_MAX = 100


async def seerr_user_for(bot, slimm_user_id):
    """The Seerr user id a member requests as: their link, else the configured default, else None."""
    link = await bot.store.run(core.get_link, slimm_user_id)
    return link[0] if link else core.SEERR_DEFAULT_USER_ID


def not_linked(prefix, again=""):
    how = f"type `{prefix}request link` to link your account." if quick_connect.URL else "ask a member who can approve requests to link you."
    return f"you are not linked to a seerr user{again} - {how}"


async def run_request(ctx, title):
    title = require_len(title.strip(), max_len=core.MAX_QUERY_LENGTH, min_len=1, field="a title")
    if await seerr_user_for(ctx.bot, ctx.author.id) is None:
        await ctx.reply(not_linked(ctx.bot.prefix, " yet"))
        return
    if await GUARD.throttled(ctx):
        return
    found = await GUARD.call(ctx, core.search, title)
    if found is None:
        return
    open_items = [r for r in found if (r.get("mediaInfo") or {}).get("status") not in core.UNAVAILABLE_FOR_REQUEST]
    if not found:
        await ctx.reply(f'nothing found for "{title}".')
        return
    if not open_items:
        await ctx.reply(f'everything matching "{title}" is already requested or available.')
        return

    async def on_choose(item):
        return await _file_request(ctx.bot, ctx.author.id, item)

    pick = Pick(ctx.author.id, ctx.author.display_name, ctx.channel_id, open_items, title, on_choose, note=_skipped_note(len(found) - len(open_items)))
    await CHOOSER.open(ctx.bot, pick, reply_to_id=ctx.reply_to_id)


def _skipped_note(count):
    return f" ({count} already requested or available, left out)" if count else ""


async def _file_request(bot, slimm_user_id, item):
    user_id = await seerr_user_for(bot, slimm_user_id)
    if user_id is None:
        return not_linked(bot.prefix, " any more")
    try:
        await core.create_request(item, user_id)
    except core.AuthError as err:
        if err.status == 403:
            return f"seerr refused **{core.result_title(item)}**: your seerr account may not request this, or has no requests left."
        return "seerr rejected the bot's api key - an admin needs to fix it."
    except ServiceUnreachable:
        return f"could not request **{core.result_title(item)}**: seerr is unavailable right now."
    except UNREACHABLE:
        return f"could not request **{core.result_title(item)}**: seerr did not accept it (it may already be requested)."
    return f"requested **{core.result_title(item)}**."


async def _details_or_placeholder(media_type, tmdb_id):
    """A title lookup that never fails the listing: a dropped or unauthorised seerr leaves the `tmdb <id>` stand-in."""
    try:
        return await core.media_details(media_type, tmdb_id)
    except (*UNREACHABLE, core.AuthError):
        return core.placeholder_details(tmdb_id)


async def run_pending(ctx):
    if await GUARD.throttled(ctx):
        return
    found = await GUARD.call(ctx, core.pending_requests)
    if found is None:
        return
    requests, total = found
    if not requests:
        await ctx.reply("no requests are waiting for approval.")
        return
    lines = []
    for request in requests:
        media = request.get("media") or {}
        info = await _details_or_placeholder(media.get("mediaType"), media.get("tmdbId"))
        year = f" ({info['year']})" if info["year"] else ""
        lines.append(f"- {info['title']}{year} [{'show' if media.get('mediaType') == 'tv' else 'movie'}] - {core.display_name(request.get('requestedBy'))}")
    more = f"\n...and {total - len(requests)} more." if total > len(requests) else ""
    await ctx.reply(f"{total} waiting for approval:\n" + "\n".join(lines) + more)


async def _approver_and_target(ctx, rest):
    """The member a link command names and the text after them, or None after saying what was wrong."""
    if ctx.is_dm:
        await ctx.use_in_channel()
        return None
    refusal = await approvals.approver_refusal(ctx, "link or unlink members")
    if refusal:
        await ctx.reply_ephemeral(refusal, public_fallback="only approvers can do that.")
        return None
    token, remainder = ((rest or "").split(None, 1) + ["", ""])[:2]
    member = await ctx.bot.space.get_member(token.lstrip("@")) if token else None
    if member is None:
        await ctx.reply(f"name a member first, for example `{ctx.bot.prefix}request link @member <seerr username>`.")
        return None
    return member, remainder.strip()


async def run_link(ctx, rest):
    if not (rest or "").strip() and quick_connect.URL:
        if not await GUARD.throttled(ctx):
            await quick_connect.start(ctx)
        return
    target = await _approver_and_target(ctx, rest)
    if target is None:
        return
    member, name = target
    name = require_len(name, max_len=NAME_MAX, min_len=1, field="a seerr username")
    if await GUARD.throttled(ctx):
        return
    user = await GUARD.call(ctx, core.find_user, name)
    if user is None:
        return
    if user is False:
        await ctx.reply(f'there is no seerr user called "{name}".')
        return
    quick_connect.cancel(member.id)
    if not await ctx.bot.store.run(core.claim_link, member.id, user["id"], core.display_name(user)):
        await ctx.reply(f'"{core.display_name(user)}" is already linked to someone else.')
        return
    await ctx.reply(f'linked {member.mention()} to the seerr user "{core.display_name(user)}"; their requests are filed as that user.', mentions=[member.mention()])


async def run_unlink(ctx, rest):
    if not (rest or "").strip():
        quick_connect.cancel(ctx.author.id)
        removed = await ctx.bot.store.run(core.remove_link, ctx.author.id)
        await ctx.reply("unlinked your account." if removed else "you were not linked to a seerr user.")
        return
    target = await _approver_and_target(ctx, rest)
    if target is None:
        return
    member, _ = target
    quick_connect.cancel(member.id)
    removed = await ctx.bot.store.run(core.remove_link, member.id)
    text = f"unlinked {member.mention()}." if removed else f"{member.mention()} was not linked to a seerr user."
    await ctx.reply(text, mentions=[member.mention()])


async def run_notify(ctx, rest):
    word = (rest or "").strip().lower()
    if word not in ("on", "off"):
        await ctx.reply(f"use `{ctx.bot.prefix}request notify on` or `{ctx.bot.prefix}request notify off`.")
        return
    await ctx.bot.store.run(ready_dms.set_wanted, ctx.author.id, word == "on")
    await ctx.reply(f"private messages about your ready requests are {word}.")


async def run_account(ctx):
    link = await ctx.bot.store.run(core.get_link, ctx.author.id)
    if link:
        state = "on" if await ctx.bot.store.run(ready_dms.wants_messages, ctx.author.id) else "off"
        text = f'you are linked to the seerr user "{link[1]}". Private messages about ready requests are {state}.'
    elif core.SEERR_DEFAULT_USER_ID is not None:
        text = "you are not linked, so your requests are filed as the shared default seerr user."
    elif quick_connect.URL:
        text = f"you are not linked. Type `{ctx.bot.prefix}request link` to link your account."
    else:
        text = "you are not linked. Ask a member who can approve requests to link you."
    await ctx.reply_ephemeral(text, public_fallback=f"see `{ctx.bot.prefix}request help`.")


def setup(bot):
    CHOOSER.register(bot)

    @bot.command(name="request", help="`<title>`, `link`, `unlink`, `notify on|off`, `account` or `help`", usage="<title>|link|unlink|notify on|off|account|help", dm=True)
    async def request_cmd(ctx, sub: str = "help", rest: str = None):
        word = sub.lower()
        if word == "link":
            await run_link(ctx, rest)
        elif word == "unlink":
            await run_unlink(ctx, rest)
        elif word == "notify":
            await run_notify(ctx, rest)
        elif word == "account":
            await run_account(ctx)
        elif word == "help":
            await ctx.reply(core.help_text(ctx.bot.prefix))
        else:
            await run_request(ctx, sub if rest is None else f"{sub} {rest}")

    @bot.command(name="requests", help="Requests waiting for approval", dm=True)
    async def requests_cmd(ctx):
        await run_pending(ctx)
