#!/usr/bin/env python3
"""Steam Deals: posts free-to-keep Steam games and pings members when a watched Steam game hits their price; see README.md."""

import asyncio
import datetime
import sys
import time
import uuid

import db
import digest
import prices
import search
import sources
from slimbots import ApiError, Bot, Chooser, Permissions, Pick, style
from slimbots.http import is_forbidden, is_token_revoked

POST_NAMESPACE = uuid.UUID("5d0c8f1e-3a47-4b62-9e15-c7a2f4d6b983")
MAX_POSTS_PER_RUN = 10
MAX_WATCHES_PER_USER = 20
RETRY_SECONDS = 600

bot = Bot(prefix="!", default_data_path="deals.db", store_migrate=db.init_db)

FREEBIES_INTERVAL = max(bot.setting("DEALS_FREEBIES_INTERVAL", 10800, type=int), 900)
WATCH_INTERVAL = max(bot.setting("DEALS_WATCH_INTERVAL", 86400, type=int), 3600)
STEAM_CC = bot.setting("DEALS_CC", "us").lower()
STEAM_DELAY = bot.setting("DEALS_STEAM_DELAY", 1.5, type=float)
TICK_SECONDS = bot.setting("DEALS_TICK_SECONDS", 60, type=int)
DEFAULT_DIGEST_HOUR = 18

transport = sources.urllib_transport
CHOOSER = Chooser("dealspick:", "pricewatch", lambda game: f"{game.name} ({game.app_id})", "watch")
CHOOSER.register(bot)
last_refusal = []


def clean(text):
    """Keeps a title from pinging anyone: an at-sign in outside text never reaches the channel."""
    return text.replace("@", " at ")


def ends_text(offer):
    return f"ends {offer.ends_at:%Y-%m-%d %H:%M} UTC" if offer.ends_at else "no end date given"


def offer_embed(offer):
    detail = f"Free to keep on {sources.STORE_NAME}, {ends_text(offer)}."
    return style.card(
        "success", title=clean(offer.title), description=detail + (f" Normally {offer.worth}." if offer.worth else ""),
        url=offer.url, footer_text=style.footer(sources.STORE_NAME),
    )


def offer_fallback(offer):
    return f"{clean(offer.title)} - free to keep on {sources.STORE_NAME}, {ends_text(offer)}\n{offer.url}"


def refusal_text(err):
    cause = (err.reason or "missing permission") if is_forbidden(err) else f"http {err.status}"
    return f"a post to the deals channel was refused ({cause}); check that I can send messages there."


async def post(channel_id, content, *, message_id, embed=None, fallback=None, mentions=()):
    assert bot.client is not None, "post runs only once connected"
    try:
        await bot.client.send(
            channel_id, content, message_id=message_id, mentions=mentions,
            **(style.send_kwargs(embed, fallback) if embed else {}),
        )
    except ApiError as err:
        if is_token_revoked(err):
            raise
        print(f"deals: could not post (http {err.status})", file=sys.stderr)
        last_refusal[:] = [refusal_text(err)]
        return False
    return True


async def configured_channel():
    return await bot.store.run(db.get_config, "channel_id")


async def stamp(key, interval, fetched):
    """Records a run; one whose fetch failed comes due again after RETRY_SECONDS instead of the whole interval."""
    now = int(time.time())
    await bot.store.run(db.set_config, key, now if fetched else now - max(interval - RETRY_SECONDS, 0))


async def check_freebies():
    """Posts each unseen live offer once; a refused post stays unseen and retries next run. Returns (posted, error)."""
    channel_id = await configured_channel()
    if not channel_id:
        return 0, ""
    offers, error = await asyncio.to_thread(sources.fetch_offers, transport)
    posted = 0
    for offer in offers:
        if posted >= MAX_POSTS_PER_RUN or await bot.store.run(db.is_seen, offer.store, offer.offer_id):
            continue
        message_id = str(uuid.uuid5(POST_NAMESPACE, f"{offer.store}|{offer.offer_id}"))
        if await post(channel_id, offer.url, message_id=message_id, embed=offer_embed(offer), fallback=offer_fallback(offer)):
            await bot.store.run(db.mark_seen, offer.store, offer.offer_id, offer.title)
            posted += 1
    await stamp("last_freebies_at", FREEBIES_INTERVAL, not error)
    return posted, error


def store_link(app_id):
    return f"https://store.steampowered.com/app/{app_id}/"


async def mention_for(user_id):
    try:
        member = await bot.space.find_member(user_id)
    except ApiError:
        return None
    return member.mention() if member else None


async def notify_price(channel_id, watch, quote, price):
    who = await mention_for(watch["user_id"])
    if who is None:
        return False
    name, target = clean(quote.name or watch["name"]), prices.format_cents(watch["target_price_cents"], watch["currency"])
    now = "free" if price == 0 else f"{prices.format_cents(price, watch['currency'])}" + (f" ({quote.discount_percent}% off)" if quote.discount_percent else "")
    text = f"{who} **{name}** is {now}, at or under your target of {target}.\n{store_link(watch['app_id'])}"
    return await post(channel_id, text, message_id=str(uuid.uuid4()), mentions=[who])


async def notify_missing(channel_id, watch):
    who = await mention_for(watch["user_id"])
    if who is None:
        return
    text = f"{who} **{clean(watch['name'])}** has not been available in the {STEAM_CC.upper()} store for {db.MISSING_AFTER} checks in a row. The watch stays until you run `{bot.prefix}pricewatch remove {watch['id']}`."
    await post(channel_id, text, message_id=str(uuid.uuid4()), mentions=[who])


async def apply_quote(channel_id, watch, quote):
    if quote.status == "error":
        return
    if quote.status == "unavailable":
        if await bot.store.run(db.record_miss, watch["id"]) == db.MISSING_AFTER:
            await notify_missing(channel_id, watch)
        return
    price = 0 if quote.status == "free" else quote.cents
    if quote.status == "ok" and quote.currency != watch["currency"]:
        return
    notified = watch["notified_price_cents"] if price <= watch["target_price_cents"] else None
    sent = False
    if prices.should_notify(price, watch["target_price_cents"], watch["notified_price_cents"]):
        sent = await notify_price(channel_id, watch, quote, price)
        notified = price if sent else watch["notified_price_cents"]
    await bot.store.run(db.record_price, watch["id"], price, quote.name or watch["name"], notified, sent)


async def owner_gone(user_id):
    """True after deleting the watches of an account the server no longer has; an outage keeps them."""
    try:
        gone = await bot.space.find_member(user_id) is None
    except ApiError:
        return False
    if gone:
        await bot.store.run(db.remove_watches_of, user_id)
    return gone


@bot.event
async def on_member_removed(frame):
    """A departed member can no longer run `pricewatch remove`, so their watches go with them."""
    if frame.get("user_id"):
        await bot.store.run(db.remove_watches_of, frame["user_id"])


async def check_watches():
    """One appdetails lookup per distinct app, spaced out for Steam's rate limit; returns how many watches were checked."""
    channel_id = await configured_channel()
    watches = await bot.store.run(db.list_watches)
    if not channel_id or not watches:
        return 0
    departed = {user_id for user_id in {w["user_id"] for w in watches} if await owner_gone(user_id)}
    watches = [w for w in watches if w["user_id"] not in departed]
    if not watches:
        return 0
    quotes = {}
    for watch in watches:
        if watch["app_id"] not in quotes:
            if quotes:
                await asyncio.sleep(STEAM_DELAY)
            quotes[watch["app_id"]] = await asyncio.to_thread(prices.fetch_quote, transport, watch["app_id"], STEAM_CC)
        await apply_quote(channel_id, watch, quotes[watch["app_id"]])
    await stamp("last_watches_at", WATCH_INTERVAL, any(quote.status != "error" for quote in quotes.values()))
    return len(watches)


def utc_today(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).date().isoformat()


async def digest_due(now=None):
    """On, with a channel, at or past the chosen UTC hour, and not yet posted today."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if await bot.store.run(db.get_config, "digest_on", "0") != "1" or not await configured_channel():
        return False
    hour = int(await bot.store.run(db.get_config, "digest_hour", DEFAULT_DIGEST_HOUR))
    return now.hour >= hour and await bot.store.run(db.get_config, "last_digest_day", "") != utc_today(now)


async def check_digest(now=None):
    """Posts today's digest once: the biggest Steam discounts not featured in the last week, no pings. Returns (games posted, error)."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    channel_id, today = await configured_channel(), utc_today(now)
    if not channel_id:
        return 0, ""
    deals, error = await asyncio.to_thread(digest.fetch_specials, transport, STEAM_CC)
    if error:
        return 0, error
    since = int(now.timestamp()) - digest.REPEAT_AFTER_DAYS * 86400
    seen = await bot.store.run(db.recent_digest_apps, since)
    unseen = [d for d in deals if d.app_id not in seen]
    text, shown = digest.render(unseen, store_link)
    if shown:
        embed = style.card("info", title=f"Steam deals for {today}", description=text, footer_text=style.footer(sources.STORE_NAME))
        message_id = str(uuid.uuid5(POST_NAMESPACE, f"digest|{today}"))
        if not await post(channel_id, "", message_id=message_id, embed=embed, fallback=f"Steam deals for {today}\n{text}"):
            return 0, ""
        await bot.store.run(db.mark_digest_apps, [d.app_id for d in unseen[:shown]], int(now.timestamp()))
    await bot.store.run(db.set_config, "last_digest_day", today)
    return shown, ""


async def due(key, interval):
    last = int(await bot.store.run(db.get_config, key, 0))
    return time.time() - last >= interval


async def run_forever():
    while True:
        try:
            if await due("last_freebies_at", FREEBIES_INTERVAL):
                await check_freebies()
            if await due("last_watches_at", WATCH_INTERVAL):
                await check_watches()
            if await digest_due():
                await check_digest()
        except Exception as err:
            if isinstance(err, ApiError) and is_token_revoked(err):
                print("slimm bot token rejected - exiting", file=sys.stderr)
                raise
            print(f"deals: {type(err).__name__}, retrying next tick", file=sys.stderr)
        await asyncio.sleep(TICK_SECONDS)


started = []


@bot.event
async def on_connect():
    if started:
        return
    started.append(True)
    bot.background(run_forever(), name="deals-loop")


MANAGE_SERVER_ONLY = "only someone with Manage Server can change the deals settings."


async def allowed(ctx):
    if ctx.author.has_permission(Permissions.MANAGE_SERVER):
        return True
    await ctx.reply_ephemeral(MANAGE_SERVER_ONLY, public_fallback=True)
    return False


@bot.group(name="deals", help="`setup`, `digest`, `now`")
async def deals_group(ctx, rest: str = ""):
    p = bot.prefix
    await ctx.reply(style.usage_text(f"{p}deals setup", f"{p}deals digest on|off", f"{p}deals now", f"{p}pricewatch <game name, Steam link or app id> <target price>"))


@deals_group.command(name="setup", help="Post free games and watch alerts in this channel")
async def deals_setup(ctx):
    if not await allowed(ctx):
        return
    await bot.store.run(db.set_config, "channel_id", ctx.channel_id)
    await bot.store.run(db.set_config, "last_freebies_at", 0)
    await ctx.reply(f"free games and price alerts go to this channel now; the first check runs within {max(TICK_SECONDS, 1)} seconds, then every {FREEBIES_INTERVAL // 3600 or 1}h.")


@deals_group.command(name="digest", help="A daily list of the best Steam discounts: on, off, or the hour in UTC", usage="[on|off|<hour 0-23>]")
async def deals_digest(ctx, setting: str = ""):
    if not await allowed(ctx):
        return
    setting = setting.strip().lower()
    if setting in ("on", "off"):
        await bot.store.run(db.set_config, "digest_on", "1" if setting == "on" else "0")
    elif setting.isdigit() and int(setting) < 24:
        await bot.store.run(db.set_config, "digest_hour", int(setting))
    elif setting:
        await ctx.reply_ephemeral(f"use `{bot.prefix}deals digest on`, `off`, or an hour from 0 to 23 (UTC).", public_fallback=True)
        return
    on = await bot.store.run(db.get_config, "digest_on", "0") == "1"
    hour = int(await bot.store.run(db.get_config, "digest_hour", DEFAULT_DIGEST_HOUR))
    where = "" if await configured_channel() else f" Run `{bot.prefix}deals setup` in the deals channel to give it somewhere to post."
    state = f"the daily digest is on, posted once a day after {hour:02d}:00 UTC." if on else "the daily digest is off."
    await ctx.reply_ephemeral(state + where, public_fallback=True)


@deals_group.command(
    name="now", help="Check for free games and price drops right away", cooldown=60, cooldown_bucket="deployment",
    requires=Permissions.MANAGE_SERVER, requires_message=MANAGE_SERVER_ONLY,
)
async def deals_now(ctx):
    if not await configured_channel():
        await ctx.reply(f"run `{bot.prefix}deals setup` in the deals channel first.")
        return
    last_refusal.clear()
    try:
        posted, error = await check_freebies()
        checked = await check_watches()
    except ApiError as err:
        if is_token_revoked(err):
            raise
        print(f"deals: check failed (http {err.status})", file=sys.stderr)
        await ctx.reply_ephemeral(f"the check failed (http {err.status}); try again in a minute.", public_fallback=True)
        return
    except Exception as err:
        print(f"deals: check failed ({type(err).__name__})", file=sys.stderr)
        await ctx.reply_ephemeral("the check failed; try again in a minute, and ask whoever runs the bot to read its log if it keeps failing.", public_fallback=True)
        return
    problems = (f" Steam giveaways failed: {error}." if error else "") + "".join(f" {why}" for why in last_refusal)
    await ctx.reply_ephemeral(f"posted {posted} new free game(s), checked {checked} watch(es).{problems}", public_fallback=True)


def quote_problem(quote, app_id):
    if quote.status == "unavailable":
        return f"Steam has no priced game with id {app_id} in the {STEAM_CC.upper()} store (it may be region locked or removed)."
    if quote.status == "free":
        return f"{clean(quote.name)} is free to play, so there is no price to watch."
    if quote.status == "error":
        return f"could not reach Steam ({quote.detail}); try again in a minute."
    return None


async def start_watch(user_id, app_id, target_cents):
    """Looks the game up and stores the watch; returns the text to tell the member, a refusal or the confirmation."""
    if await bot.store.run(db.count_watches, user_id) >= MAX_WATCHES_PER_USER:
        return f"you can watch at most {MAX_WATCHES_PER_USER} games; remove one first."
    quote = await asyncio.to_thread(prices.fetch_quote, transport, app_id, STEAM_CC)
    problem = quote_problem(quote, app_id)
    if problem:
        return problem
    watch_id, created = await bot.store.run(db.add_watch, user_id, app_id, quote.name, target_cents, quote.currency, quote.cents)
    now, target_text = prices.format_cents(quote.cents, quote.currency), prices.format_cents(target_cents, quote.currency)
    verb = "watching" if created else "updated the watch on"
    where = "" if await configured_channel() else f" No deals channel is set yet, so ask a moderator to run `{bot.prefix}deals setup`."
    return f"{verb} **{clean(quote.name)}** (app {app_id}) as `{watch_id}`: now {now}, I will mention you in the deals channel at {target_text} or less.{where}"


async def resolve_game(ctx, target, target_cents):
    """An app id from a link, an id or an unambiguous game name; None once the member has been told why not, or has a pick list."""
    try:
        return prices.parse_app_id(target)
    except prices.PriceError:
        pass
    result = await asyncio.to_thread(search.search_game, transport, target, STEAM_CC)
    if result.best:
        return result.best.app_id
    if result.choices:
        await offer_choices(ctx, target, target_cents, result.choices)
        return None
    shown = clean(target)[:60]
    problem = f"could not search Steam ({result.error}); try again in a minute, or give me the app id." if result.error \
        else f'Steam has no game matching "{shown}"; try the store link, or the app id from the store page\'s address.'
    await ctx.reply_ephemeral(problem, public_fallback=True)
    return None


async def offer_choices(ctx, target, target_cents, games):
    async def on_choose(game):
        return await start_watch(ctx.author.id, game.app_id, target_cents)

    pick = Pick(ctx.author.id, ctx.author.display_name, ctx.channel_id, list(games), clean(target)[:60], on_choose)
    await CHOOSER.open(bot, pick, reply_to_id=ctx.message.get("id"))


@bot.group(name="pricewatch", help="`<game name, Steam link or app id> <target price>`, `list`, `remove <id>`", cooldown=3)
async def watch_group(ctx, rest: str = ""):
    target, price = (["", ""] + rest.rsplit(None, 1))[-2:]
    if not target.strip() or not price.strip():
        await ctx.reply_ephemeral(style.usage_text(f"{bot.prefix}pricewatch <game name, Steam link or app id> <target price>", f"{bot.prefix}pricewatch list", f"{bot.prefix}pricewatch remove <id>"), public_fallback=True)
        return
    try:
        target_cents = prices.parse_price_cents(price)
    except prices.PriceError as err:
        await ctx.reply_ephemeral(str(err), public_fallback=True)
        return
    app_id = await resolve_game(ctx, target.strip(), target_cents)
    if app_id is not None:
        await ctx.reply_ephemeral(await start_watch(ctx.author.id, app_id, target_cents), public_fallback=True)


@watch_group.command(name="list", help="Your price watches")
async def watch_list(ctx):
    watches = await bot.store.run(db.list_watches, ctx.author.id)
    if not watches:
        await ctx.reply_ephemeral(f"no watches yet - try `{bot.prefix}pricewatch <game name, Steam link or app id> <target price>`.", public_fallback=True)
        return
    lines = []
    for w in watches:
        last = prices.format_cents(w["last_price_cents"], w["currency"]) if w["last_price_cents"] is not None else "not checked yet"
        lines.append(f"`{w['id']}` {clean(w['name'])} - now {last}, target {prices.format_cents(w['target_price_cents'], w['currency'])}")
    await ctx.reply_ephemeral("\n".join(lines), public_fallback=True)


@watch_group.command(name="remove", help="Stop a price watch", usage="<id>")
async def watch_remove(ctx, watch_id: int):
    removed = await bot.store.run(db.remove_watch, watch_id, ctx.author.id)
    await ctx.reply_ephemeral(f"removed watch `{watch_id}`." if removed else f"you have no watch `{watch_id}`.", public_fallback=True)


def main():
    try:
        raise SystemExit(bot.run() or 0)
    except RuntimeError as err:
        raise SystemExit(str(err))


if __name__ == "__main__":
    main()
