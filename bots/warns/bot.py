#!/usr/bin/env python3
"""bot-warns: strike history per member with thresholds that escalate to a timeout or a removal; see README.md."""

import time

from slimbots import ApiError, Bot, Duration, Member, Permissions, style
from slimbots.http import is_forbidden
from slimbots.text import escape_mentions, format_duration

MAX_REASON = 300
# The server refuses a longer private answer, so the list shows as many of the latest warns as fit.
MAX_LIST_LENGTH = 3800
MAX_RULES = 10
SECONDS_PER_DAY = 86400
MAX_TIMEOUT_SECONDS = 28 * SECONDS_PER_DAY
RULE_NEEDS = {"kick": Permissions.BAN_MEMBERS, "timeout": Permissions.KICK_MEMBERS}
ALL_BITS = tuple(bit for name, bit in vars(Permissions).items() if name.isupper() and name != "NONE" and isinstance(bit, int))


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS warns (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, moderator_id TEXT NOT NULL,
            reason TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS warns_by_user ON warns (user_id, created_at);
        CREATE TABLE IF NOT EXISTS rules (
            warn_count INTEGER PRIMARY KEY, action TEXT NOT NULL, seconds INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()


bot = Bot(prefix="!", default_data_path="warns.db", store_migrate=init_db)

LOG_CHANNEL = bot.setting("WARNS_LOG_CHANNEL", "")
EXPIRE_DAYS = bot.setting("WARNS_EXPIRE_DAYS", 0, type=int)

NEEDS_KICK = "only someone with Kick Members can do that."
NEEDS_SERVER = "only someone with Manage Server can change the escalation rules."


def _cutoff():
    return int(time.time()) - EXPIRE_DAYS * SECONDS_PER_DAY if EXPIRE_DAYS > 0 else 0


def add_warn(conn, user_id, moderator_id, reason):
    cur = conn.execute(
        "INSERT INTO warns (user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?)",
        (user_id, moderator_id, reason, int(time.time())),
    )
    conn.commit()
    return cur.lastrowid


def active_warns(conn, user_id):
    return conn.execute(
        "SELECT id, moderator_id, reason, created_at FROM warns WHERE user_id = ? AND created_at >= ? ORDER BY id",
        (user_id, _cutoff()),
    ).fetchall()


def delete_warn(conn, warn_id):
    cur = conn.execute("DELETE FROM warns WHERE id = ?", (warn_id,))
    conn.commit()
    return cur.rowcount > 0


def warn_owner(conn, warn_id):
    row = conn.execute("SELECT user_id FROM warns WHERE id = ?", (warn_id,)).fetchone()
    return row[0] if row else None


def clear_warns(conn, user_id):
    cur = conn.execute("DELETE FROM warns WHERE user_id = ?", (user_id,))
    conn.commit()
    return cur.rowcount


def forget_member(conn, user_id):
    """Drops a deleted account's own warns, and its id from the warns it gave."""
    conn.execute("UPDATE warns SET moderator_id = '' WHERE moderator_id = ?", (user_id,))
    clear_warns(conn, user_id)


@bot.event
async def on_member_deleted(frame):
    await bot.store.run(forget_member, frame["user_id"])


def rule_at(conn, warn_count):
    return conn.execute("SELECT action, seconds FROM rules WHERE warn_count = ?", (warn_count,)).fetchone()


def all_rules(conn):
    return conn.execute("SELECT warn_count, action, seconds FROM rules ORDER BY warn_count").fetchall()


def set_rule(conn, warn_count, action, seconds):
    conn.execute(
        "INSERT INTO rules (warn_count, action, seconds) VALUES (?, ?, ?) "
        "ON CONFLICT (warn_count) DO UPDATE SET action = excluded.action, seconds = excluded.seconds",
        (warn_count, action, seconds),
    )
    conn.commit()


def delete_rule(conn, warn_count):
    cur = conn.execute("DELETE FROM rules WHERE warn_count = ?", (warn_count,))
    conn.commit()
    return cur.rowcount > 0


def describe_rule(action, seconds):
    if action == "kick":
        return "remove them from the space"
    return f"time them out for {format_duration(seconds, 'exact')}"


def parse_action(tokens):
    """(action, seconds) from `timeout <duration>` or `kick`, or None for anything else."""
    if tokens[:1] == ["kick"] and len(tokens) == 1:
        return "kick", 0
    if tokens[:1] == ["timeout"] and len(tokens) == 2:
        seconds = Duration.parse(tokens[1].lower())
        if seconds and seconds <= MAX_TIMEOUT_SECONDS:
            return "timeout", int(seconds)
    return None


async def write_log(text, *members):
    if not LOG_CHANNEL:
        return
    try:
        await bot.client.send(LOG_CHANNEL, text, mentions=[member.mention() for member in members])
    except ApiError as err:
        print(f"warns: the log channel refused a post (http {err.status})")


async def escalate(member, count, rule):
    """Runs the rule for exactly this many warns; returns a sentence about what happened, or '' for no rule."""
    if rule is None:
        return ""
    action, seconds = rule
    try:
        if action == "kick":
            await bot.client.call("PUT", f"/members/{member.id}/removal", {"reason": f"warns: {count} warns"})
        else:
            await bot.client.time_out_member(member.id, seconds, reason=f"warns: {count} warns")
    except ApiError as err:
        need = "Ban Members" if action == "kick" else "Kick Members"
        cause = f"I need {need} for that" if is_forbidden(err) else f"the server refused it (http {err.status})"
        return f"At {count} warns the rule says to {describe_rule(action, seconds)}, but {cause}."
    return f"At {count} warns: {describe_rule(action, seconds)}."


def _held(member):
    return {bit for bit in ALL_BITS if member.has_permission(bit)}


def _timed_out(member):
    until = member.timed_out_until
    return isinstance(until, int) and until > time.time() * 1000


async def _rank_is_known(target):
    """Whether the target's granted permissions are readable; without the role table the route's timeout-reduced bits would understate them."""
    space = bot.space
    if space.roles_readable is not False:
        return True
    if _timed_out(target) or not bot.permissions_readable:
        return False
    try:
        return await space.refresh_permissions(target)
    except ApiError:
        return False


def unreadable_rank(target):
    return f"I cannot read where {escape_mentions(target.display_name)} stands on the role ladder to check you may"


def out_of_reach(target):
    return f"{escape_mentions(target.display_name)} ranks at or above you; ask someone who outranks them"


async def refusal_for(invoker, target, rule):
    """Why `invoker` could not run this rule on `target` themselves, by the server's own tests, or None when they could."""
    if rule is None:
        return None
    action, seconds = rule
    does = f"this warn would {describe_rule(action, seconds)}"
    if not invoker.has_permission(RULE_NEEDS[action]):
        need = "Ban Members" if action == "kick" else "Kick Members"
        return f"{does}, and only someone with {need} can do that."
    reach = await bot.space.ladder_reach(invoker, target)
    if reach is None:
        return f"{does}, but {unreadable_rank(target)}."
    if not reach:
        return f"{does}, and {out_of_reach(target)}."
    if invoker.is_owner:
        return None
    name = escape_mentions(target.display_name)
    if not await _rank_is_known(target):
        return f"{does}, but I cannot read {name}'s permissions to check you may."
    if not _held(target).issubset(_held(invoker)):
        return f"{does}, and {name} holds permissions you do not; ask someone who outranks them."
    return None


@bot.command(name="warn", help="Give a member a warn; a rule may time them out or remove them", usage="<@member> [reason]", requires=Permissions.KICK_MEMBERS, requires_message=NEEDS_KICK)
async def warn(ctx, member: Member, reason: str = ""):
    if member.id == ctx.author.id or member.is_bot:
        await ctx.reply_ephemeral("you can warn another person, not yourself or a bot.", public_fallback=True)
        return
    if getattr(member, "is_owner", False):
        await ctx.reply_ephemeral("nobody can warn the space owner.", public_fallback=True)
        return
    reason = escape_mentions(reason.strip()[:MAX_REASON]) or "no reason given"
    store = bot.store
    warn_id = await store.run(add_warn, member.id, ctx.author.id, reason)
    count = len(await store.run(active_warns, member.id))
    rule = await store.run(rule_at, count)
    refusal = await refusal_for(ctx.author, member, rule)
    if refusal:
        await store.run(delete_warn, warn_id)
        await ctx.reply_ephemeral(f"not warned: {refusal}", public_fallback=True)
        return
    outcome = await escalate(member, count, rule)
    line = f"{ctx.author.mention()} warned {member.mention()} ({count} active): {reason}"
    await write_log(line + (f"\n{outcome}" if outcome else ""), ctx.author, member)
    await ctx.reply(f"{member.mention()} has {count} active warn{'s' if count != 1 else ''}." + (f" {outcome}" if outcome else ""), mentions=[member.mention()])


@bot.command(name="warns", help="A member's warns; you can always see your own", usage="[@member]")
async def warns(ctx, member: Member = None):
    target = member or ctx.author
    if target.id != ctx.author.id and not ctx.author.has_permission(Permissions.KICK_MEMBERS):
        await ctx.reply_ephemeral(NEEDS_KICK, public_fallback=True)
        return
    rows = await bot.store.run(active_warns, target.id)
    if not rows:
        await ctx.reply_ephemeral(f"{target.display_name} has no active warns.", public_fallback=True)
        return
    await ctx.reply_ephemeral(list_text(target.display_name, rows))


def list_text(name, rows):
    """The member's warns, oldest first; when they do not all fit, the latest ones."""
    shown, length = [], 0
    for warn_id, _moderator, reason, created in reversed(rows):
        line = f"- #{warn_id} {time.strftime('%Y-%m-%d', time.gmtime(created))}: {reason}"
        length += len(line) + 1
        if length > MAX_LIST_LENGTH:
            break
        shown.append(line)
    lines = [f"{name} has {len(rows)} active warn{'s' if len(rows) != 1 else ''}:", *reversed(shown)]
    if len(shown) < len(rows):
        lines.append(f"(the latest {len(shown)} of {len(rows)})")
    return "\n".join(lines)


@bot.command(name="unwarn", help="Remove one warn by its number, or all of a member's with `clear @member`", usage="<number> | clear <@member>", requires=Permissions.KICK_MEMBERS, requires_message=NEEDS_KICK)
async def unwarn(ctx, first: str, member: Member = None):
    if first.lower() == "clear" and member is not None:
        refusal = await unwarn_refusal(ctx.author, member)
        if refusal:
            await ctx.reply_ephemeral(f"not cleared: {refusal}", public_fallback=True)
            return
        removed = await bot.store.run(clear_warns, member.id)
        await write_log(f"{ctx.author.mention()} cleared {removed} warn(s) for {member.mention()}", ctx.author, member)
        await ctx.reply_ephemeral(f"cleared {removed} warn{'s' if removed != 1 else ''} for {member.display_name}.", public_fallback=True)
        return
    if not (first.isdecimal() and len(first) <= 12):
        await ctx.reply_ephemeral(style.usage_text(f"{bot.prefix}unwarn <number>", f"{bot.prefix}unwarn clear @member"), public_fallback=True)
        return
    owner_id = await bot.store.run(warn_owner, int(first))
    if owner_id is None:
        await ctx.reply_ephemeral(f"there is no warn #{first}.", public_fallback=True)
        return
    warned = await bot.space.find_member(owner_id)
    refusal = await unwarn_refusal(ctx.author, warned) if warned is not None else None
    if refusal:
        await ctx.reply_ephemeral(f"not removed: {refusal}", public_fallback=True)
        return
    await bot.store.run(delete_warn, int(first))
    await write_log(f"{ctx.author.mention()} removed warn #{first}", ctx.author)
    await ctx.reply_ephemeral(f"removed warn #{first}.", public_fallback=True)


async def unwarn_refusal(invoker, target):
    """Why `invoker` may not take warns off `target`: their own, or someone not below them on the ladder; None when they may."""
    reach = await bot.space.ladder_reach(invoker, target)
    if invoker.is_owner and reach is not None:
        return None
    if target.id == invoker.id:
        return "those are your own warns; ask someone who outranks you."
    if reach is None:
        return f"{unreadable_rank(target)}."
    return None if reach else f"{out_of_reach(target)}."


@bot.group(name="warnrule", help="What happens at a number of warns: `add`, `remove`, `list`")
async def warnrule(ctx, rest: str = ""):
    await _rules_listing(ctx)


async def _rules_listing(ctx):
    rules = await bot.store.run(all_rules)
    p = bot.prefix
    if not rules:
        await ctx.reply_ephemeral(f"no rules yet; warns only add up. Try `{p}warnrule add 3 timeout 1h`.", public_fallback=True)
        return
    await ctx.reply_ephemeral("\n".join(f"- {n} warns: {describe_rule(a, s)}" for n, a, s in rules), public_fallback=True)


@warnrule.command(name="list", help="The escalation rules")
async def warnrule_list(ctx):
    await _rules_listing(ctx)


@warnrule.command(name="add", help="Act when a member reaches a number of warns", usage="<count> timeout <duration> | <count> kick", requires=Permissions.MANAGE_SERVER, requires_message=NEEDS_SERVER)
async def warnrule_add(ctx, args: str = ""):
    tokens = args.split()
    action = parse_action(tokens[1:]) if tokens and tokens[0].isdigit() and int(tokens[0]) > 0 else None
    if action is None:
        p = bot.prefix
        usage = style.usage_text(f"{p}warnrule add 3 timeout 1h", f"{p}warnrule add 5 kick")
        await ctx.reply_ephemeral(f"{usage} A timeout can be at most {format_duration(MAX_TIMEOUT_SECONDS, 'exact')}.", public_fallback=True)
        return
    if len(await bot.store.run(all_rules)) >= MAX_RULES and await bot.store.run(rule_at, int(tokens[0])) is None:
        await ctx.reply_ephemeral(f"keep it to {MAX_RULES} rules; remove one first.", public_fallback=True)
        return
    await bot.store.run(set_rule, int(tokens[0]), *action)
    await ctx.reply_ephemeral(f"at {int(tokens[0])} warns: {describe_rule(*action)}.", public_fallback=True)


@warnrule.command(name="remove", help="Drop the rule at a number of warns", usage="<count>", requires=Permissions.MANAGE_SERVER, requires_message=NEEDS_SERVER)
async def warnrule_remove(ctx, count: str = ""):
    if not count.isdigit() or not await bot.store.run(delete_rule, int(count)):
        await ctx.reply_ephemeral(f"there is no rule at {escape_mentions(count[:20]) or 'that'} warns.", public_fallback=True)
        return
    await ctx.reply_ephemeral(f"removed the rule at {int(count)} warns.", public_fallback=True)


if __name__ == "__main__":
    bot.run_cli()
