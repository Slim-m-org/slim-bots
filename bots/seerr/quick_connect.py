"""`!request link` for a member's own account: Jellyfin Quick Connect proves who they are, then Seerr's user with that id is linked.
The secret and the access token live only in these calls; neither is stored or logged."""

import asyncio

from slimbots import ApiError
from slimbots.http import is_token_revoked
from slimbots.urlpolicy import service_url_problem
from slimbots.web import JsonService, ServiceAuthError, ServiceError, ServiceHTTPError, ServiceUnreachable

import approvals
import seerr_core as core

POLL_SECONDS = 3
WAIT_SECONDS = 300
URL = ""
ALLOW_HTTP = False
TRANSPORT = None
_waiting = {}  # member id -> the object that marks their current wait


def configure(bot):
    global URL, ALLOW_HTTP
    URL = (bot.setting("JELLYFIN_URL", "") or "").rstrip("/")
    ALLOW_HTTP = bot.setting("JELLYFIN_ALLOW_HTTP", False, type=bool)


def url_problem():
    if not URL:
        return None
    return service_url_problem("JELLYFIN_URL", URL, allow_http=ALLOW_HTTP, bare_hostnames=True, opt_in="JELLYFIN_ALLOW_HTTP")


async def _jellyfin(method, path, *, params=None, body=None, token=None):
    """One call under Jellyfin's `MediaBrowser` header, whose four client fields Quick Connect requires."""
    header = f'MediaBrowser Client="slim-m seerr bot", Device="slim-m bot", DeviceId="{core.NAMESPACE}", Version="1.0"'
    if token:
        header += f', Token="{token}"'
    service = JsonService(
        "jellyfin", URL, headers={"authorization": header}, user_agent="slimm-bot-seerr/1.0", auth_statuses=(401,), transport=TRANSPORT,
    )
    return await service.request(method, path, params=params, body=body)


async def _tell(bot, member, text):
    """A private message; False when it could not be delivered."""
    try:
        dm = await bot.client.open_dm(member)
        await bot.client.send(dm.channel_id, text)
    except ApiError as err:
        if is_token_revoked(err):
            raise
        bot.log.warning("could not message %s: %s", member, err)
        return False
    return True


def cancel(member):
    """Ends a member's wait, so a code entered later links nothing."""
    _waiting.pop(member, None)


async def start(ctx):
    bot, member = ctx.bot, ctx.author.id
    if member in _waiting:
        await ctx.reply("a link is already waiting for you; enter the code from my private message.")
        return
    wait = _waiting[member] = object()
    started = False
    try:
        try:
            opened = await _jellyfin("POST", "/QuickConnect/Initiate")
            code, secret = opened["Code"], opened["Secret"]
        except ServiceAuthError:
            await ctx.reply("Quick Connect is turned off in Jellyfin; an admin can turn it on, or an approver can link you.")
            return
        except (ServiceError, KeyError, TypeError):
            await ctx.reply("Jellyfin is unavailable right now; try again later.")
            return
        text = (
            f"Your Quick Connect code:\n```\n{code}\n```\nIn Jellyfin, open the user menu, choose Quick Connect and enter it within 5 minutes.\n"
            "Do not give this code to anyone, and only enter a code you asked for yourself."
        )
        if not await _tell(bot, member, text):
            await ctx.reply("I could not send you a private message, so no code was given out. Check that you have not blocked me.")
            return
        bot.background(_finish(ctx, wait, secret), name=f"quickconnect-{member}")
        started = True
        await ctx.reply("I sent you a code in a private message.")
    finally:
        if not started:
            _release(member, wait)


def _release(member, wait):
    if _waiting.get(member) is wait:
        del _waiting[member]


async def _finish(ctx, wait, secret):
    member = ctx.author.id
    try:
        text = await _link_when_approved(ctx, wait, secret)
        if text:
            await _tell(ctx.bot, member, text)
    finally:
        _release(member, wait)


async def _link_when_approved(ctx, wait, secret):
    """Waits for the code to be entered and links; returns what to tell the member, None when the wait was cancelled."""
    bot, member = ctx.bot, ctx.author.id
    again = f"type `{bot.prefix}request link` for a new code."
    try:
        approved = await _approved(member, wait, secret)
        if _waiting.get(member) is not wait:
            return None
        if not approved:
            return f"the code was not entered in time; {again}"
        jellyfin_id = await _identify(bot, secret)
    except (ServiceError, KeyError, TypeError, AttributeError) as err:
        bot.log.warning("quick connect for %s failed: %s", member, type(err).__name__)
        return f"Jellyfin did not complete the link; {again}"
    try:
        user = await _seerr_user(jellyfin_id)
    except (ServiceError, TypeError, AttributeError):
        return f"Seerr is unavailable right now; {again}"
    if user is None:
        return "Seerr has no user for your Jellyfin account. Sign in to Seerr with it once, then try again."
    name = core.display_name(user)
    if core.is_privileged(user) and await approvals.approver_refusal(ctx, "link this account"):
        return f'the Seerr user "{name}" can manage requests, so only an approver can link it. Ask one to link you.'
    if _waiting.get(member) is not wait:
        return None
    if not await bot.store.run(core.claim_link, member, user["id"], name):
        return f'the Seerr user "{name}" is already linked to someone else. Ask an approver to sort it out.'
    return (
        f'Linked to the Seerr user "{name}". You get a private message when your requests are ready; '
        f"`{bot.prefix}request notify off` turns that off."
    )


async def _approved(member, wait, secret):
    """True once the member entered the code, False when it ran out or the wait was cancelled; a dropped connection is waited out, an expired code is not."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_SECONDS
    while loop.time() < deadline:
        await asyncio.sleep(POLL_SECONDS)
        if _waiting.get(member) is not wait:
            return False
        try:
            state = await _jellyfin("GET", "/QuickConnect/Connect", params={"secret": secret})
        except ServiceUnreachable:
            continue
        except ServiceHTTPError as err:
            if err.status == 404:
                return False
            continue
        if state.get("Authenticated"):
            return True
    return False


async def _identify(bot, secret):
    """The Jellyfin user id behind an approved code; the session this opens is closed again at once."""
    signed_in = await _jellyfin("POST", "/Users/AuthenticateWithQuickConnect", body={"Secret": secret})
    try:
        await _jellyfin("POST", "/Sessions/Logout", token=signed_in["AccessToken"])
    except ServiceError as err:
        bot.log.warning("could not close the Jellyfin session opened for a link: %s", type(err).__name__)
    return signed_in["User"]["Id"]


def _plain_id(value):
    return str(value or "").replace("-", "").lower()


async def _seerr_user(jellyfin_id):
    wanted = _plain_id(jellyfin_id)
    return next((u for u in await core.all_users() if wanted and _plain_id(u.get("jellyfinUserId")) == wanted), None)
