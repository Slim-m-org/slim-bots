#!/usr/bin/env python3
"""bot-roles: self-service roles - `!role <name>`, `!role remove <name>`, `!role mine`, `!roles`, `!roles status`, `!rolemenu`; see README.md."""

import uuid

import menu_store
from slimbots import Bot, Button, KeyValueTable, Permissions, rows
from slimbots.http import ApiError, is_forbidden, is_not_found

# Namespace for the first listing id of a channel; a replacement id is stored once the first one is deleted.
LISTING_NAMESPACE = uuid.UUID("d1f6a9d0-0f0f-4b6a-9b0f-2f6b6f0f9a10")


bot = Bot(prefix="!", require_channels=True, default_data_path="roles.db", store_migrate=menu_store.init_db)
ROLES = bot.setting("SLIMM_ROLES", {}, type=dict)

# The server allows 5 rows of 5 buttons per message (components.rs MAX_ROWS * MAX_BUTTONS_PER_ROW).
MAX_MENU_ROLES = 25
MAX_BUTTONS_PER_ROW = 5
MAX_TITLE = 200
MENU_PREFIX = "rolemenu:"


def normalize(name):
    return " ".join(name.split()).casefold()


def find_role(name):
    """The configured (name, id) a typed name means, matched ignoring case and spacing, or None."""
    wanted = normalize(name)
    return next(((known, role_id) for known, role_id in ROLES.items() if normalize(known) == wanted), None)


def unusable_role_names(mapping):
    """Names nobody could type: a subcommand word, or a repeat of an earlier name once case is ignored."""
    seen, bad = set(), []
    for name in mapping:
        key = normalize(name)
        if key in ("mine", "remove") or key.startswith("remove ") or key in seen:
            bad.append(name)
        seen.add(key)
    return bad


STATE = KeyValueTable("state")


def listing_message_id():
    return str(uuid.uuid5(LISTING_NAMESPACE, bot.channel))


def _start_listing(conn, channel_id, message_id):
    STATE.set(conn, f"listing-pending:{channel_id}", message_id)
    conn.commit()


def _remember_listing_id(conn, channel_id, message_id):
    STATE.set(conn, f"listing-message:{channel_id}", message_id)
    STATE.set(conn, f"listing-dismissed:{channel_id}", "")
    STATE.set(conn, f"listing-pending:{channel_id}", "")
    conn.commit()


def _dismiss_listing(conn, channel_id):
    STATE.set(conn, f"listing-dismissed:{channel_id}", "1")
    conn.commit()


def _listing_state(conn, channel_id):
    message, pending, dismissed = (STATE.get(conn, f"listing-{key}:{channel_id}") for key in ("message", "pending", "dismissed"))
    return message, pending, bool(dismissed)


def listing_text():
    lines = [
        "**Self-service roles**",
        f"`{bot.prefix}role <name>` to add one, `{bot.prefix}role remove <name>` to drop it, `{bot.prefix}role mine` to see what you hold.",
        "",
    ]
    lines.extend(f"- `{name}`" for name in ROLES)
    return "\n".join(lines)


async def post_listing():
    """Keeps the role listing current on every connect by editing it in place; only a channel that never had one gets a new message.
    A listing someone deleted stays gone until `roles post`, or every reconnect would put it back."""
    store = await bot.open_store(migrate=menu_store.init_db)
    stored, pending, dismissed = await store.run(_listing_state, bot.channel)
    if pending:
        await send_fresh_listing(store, pending)
        return
    if dismissed:
        return
    try:
        await bot.client.edit_message(bot.channel, stored or listing_message_id(), listing_text())
    except ApiError as err:
        # A proxy's bare 404 while the server restarts does not mean the listing was deleted.
        if not (is_not_found(err) and err.reason):
            raise
        if stored:
            await store.run(_dismiss_listing, bot.channel)
            return
        await send_fresh_listing(store)


async def send_fresh_listing(store, message_id=None):
    """A deleted message keeps its id on the server, so reposting under that id would replay the tombstone.
    The id is kept before the send and counts as the listing only once the send went through, so a refused post is tried again."""
    message_id = message_id or str(uuid.uuid4())
    await store.run(_start_listing, bot.channel, message_id)
    await bot.client.send(bot.channel, listing_text(), message_id=message_id)
    await store.run(_remember_listing_id, bot.channel, message_id)


async def my_permissions():
    """The bot's own bits, read fresh: an admin grants them while it runs, and diagnostics must see that."""
    return (await bot.client.me()).get("permissions", 0)


async def fetch_role_permissions(role_id):
    """The configured role's own permission bits, or None if unreadable (needs MANAGE_ROLES, or the role is gone)."""
    try:
        roles = await bot.client.list_roles()
    except ApiError as err:
        if is_forbidden(err):
            return None
        raise
    return next((role["permissions"] for role in roles if role["id"] == role_id), None)


async def escalation_explanation(role_name, role_id):
    """Names the exact permission gap - a 403 alone cannot say which guard fired, so this asks `GET /roles` too."""
    held = await my_permissions()
    if not (held & Permissions.MANAGE_ROLES):
        return (
            "I can't grant or remove any role here, not even a zero-permission one - I don't hold MANAGE_ROLES "
            "myself. An admin needs to grant this bot's own account MANAGE_ROLES before self-service roles can work at all."
        )
    role_permissions = await fetch_role_permissions(role_id)
    if role_permissions is None:
        return (
            f"I hold MANAGE_ROLES but still can't grant `{role_name}` - either it was deleted, or something else "
            "is wrong. An admin should check it still exists."
        )
    missing = Permissions.names(role_permissions & ~held)
    if not missing:
        return (
            f"granting `{role_name}` was refused, but I hold everything it carries - an admin should check my "
            "role assignment did not just change."
        )
    named = ", ".join(missing)
    return (
        f"I hold MANAGE_ROLES, but `{role_name}` also carries {named}, which I don't hold myself. An admin needs "
        f"to grant this bot's own account {named} before it can hand out `{role_name}`."
    )


async def refusal_text(err, role_name, role_id):
    """The reply for a 403 on a role change: the role ladder's own refusal, else the permission-gap diagnosis."""
    body = err.body if isinstance(err.body, dict) else {}
    if body.get("code") == "role_hierarchy":
        return (
            "I can't change roles for the Space owner or for members who rank at or above me. "
            "Use Settings > Members to change theirs."
        )
    return await escalation_explanation(role_name, role_id)


async def grant(ctx, typed):
    found = find_role(typed)
    if found is None:
        await ctx.reply(f"no role called `{typed}` is offered here - try `{bot.prefix}roles`.")
        return
    role_name, role_id = found
    try:
        await bot.space.grant_role(ctx.author, role_id)
    except ApiError as err:
        if is_forbidden(err):
            await ctx.reply(await refusal_text(err, role_name, role_id))
            return
        if is_not_found(err):
            await ctx.reply(f"`{role_name}` is misconfigured on my end - ask an admin to check it.")
            return
        raise
    await ctx.reply(f"done - you have `{role_name}` now.")


async def revoke(ctx, typed):
    found = find_role(typed)
    if found is None:
        await ctx.reply(f"no role called `{typed}` is offered here - try `{bot.prefix}roles`.")
        return
    role_name, role_id = found
    try:
        await bot.space.revoke_role(ctx.author, role_id)
    except ApiError as err:
        if is_forbidden(err):
            await ctx.reply(await refusal_text(err, role_name, role_id))
            return
        raise
    await ctx.reply(f"removed `{role_name}`.")


async def show_mine(ctx):
    held = set(ctx.author.role_ids)
    mine = [name for name, role_id in ROLES.items() if role_id in held]
    if mine:
        await ctx.reply(f"you hold: {', '.join(mine)}")
    else:
        await ctx.reply("you hold none of the roles offered here.")


async def show_status(ctx):
    """The same diagnosis a failed grant gives, but on demand and for every configured role at once."""
    held = await my_permissions()
    lines = [f"I hold: {', '.join(Permissions.names(held)) or 'nothing'}"]
    if not (held & Permissions.MANAGE_ROLES):
        lines.append("MANAGE_ROLES is missing, so no role here is grantable yet.")
        await ctx.reply("\n".join(lines))
        return
    for name, role_id in ROLES.items():
        role_permissions = await fetch_role_permissions(role_id)
        if role_permissions is None:
            lines.append(f"`{name}`: cannot verify (role missing or unreadable)")
            continue
        missing = Permissions.names(role_permissions & ~held)
        lines.append(f"`{name}`: grantable" if not missing else f"`{name}`: missing {', '.join(missing)}")
    await ctx.reply("\n".join(lines))


@bot.command(name="roles", help="List self-service roles, `status` to diagnose what's grantable, or `post` to put the listing back", usage="[status | post]")
async def roles_cmd(ctx, sub: str = None):
    if sub and sub.lower() == "status":
        await show_status(ctx)
        return
    if sub and sub.lower() == "post":
        if not await ctx.author_can(Permissions.MANAGE_ROLES):
            await ctx.reply("only someone with Manage Roles can post the listing.")
            return
        await send_fresh_listing(await bot.open_store(migrate=menu_store.init_db))
        return
    await ctx.reply(listing_text())


@bot.command(name="role", help="Add a role, `remove <name>` to drop it, `mine` to see what you hold", usage="<name> | remove <name> | mine")
async def role_cmd(ctx, name: str):
    action, rest = (name.split(None, 1) + ["", ""])[:2]
    if normalize(name) == "mine":
        await show_mine(ctx)
        return
    if action.lower() == "remove" and rest.strip():
        await revoke(ctx, rest.strip())
        return
    await grant(ctx, name.strip())


def menu_layout(menu_roles):
    buttons = [Button(label[:80], f"{MENU_PREFIX}{role_id}") for label, role_id in menu_roles]
    return rows(*[buttons[i:i + MAX_BUTTONS_PER_ROW] for i in range(0, len(buttons), MAX_BUTTONS_PER_ROW)])


def self_assignable(role_id):
    return role_id in ROLES.values()


def name_of(role_id):
    return next((name for name, known in ROLES.items() if known == role_id), role_id)


async def private(ctx, text):
    await ctx.reply_ephemeral(text, public_fallback=True)


def parse_create(arg):
    """(pick_one, title, [typed role names]) from `[--one] <title> | <role>, <role>`."""
    first, rest = (arg.split(None, 1) + ["", ""])[:2]
    pick_one = first == "--one"
    text = rest if pick_one else arg.strip()
    title, _, names = text.partition("|")
    return pick_one, " ".join(title.split()), [n.strip() for n in names.split(",") if n.strip()]


def resolve_roles(typed_names):
    """([(configured name, role id)], refusal text or None); only self-assignable roles, each at most once."""
    entries = []
    for typed in typed_names:
        found = find_role(typed)
        if found is None:
            return [], f"`{typed}` is not on the self-assignable list, so it cannot go in a menu - see `{bot.prefix}roles`."
        if found[1] not in [role_id for _, role_id in entries]:
            entries.append(found)
    return entries, None


async def create_menu(ctx, arg):
    pick_one, title, names = parse_create(arg)
    if not title or not names:
        await private(ctx, f"usage: `{bot.prefix}rolemenu create [--one] <title> | <role>, <role>`")
        return
    if len(title) > MAX_TITLE:
        await private(ctx, f"keep the title under {MAX_TITLE} characters.")
        return
    entries, refusal = resolve_roles(names)
    if refusal is None and len(entries) > MAX_MENU_ROLES:
        refusal = f"a menu holds at most {MAX_MENU_ROLES} roles."
    if refusal:
        await private(ctx, refusal)
        return
    message_id = str(uuid.uuid4())
    store = await bot.open_store()
    await store.run(menu_store.create_menu, message_id, ctx.channel_id, title, pick_one, entries)
    try:
        await bot.client.send(ctx.channel_id, title, message_id=message_id, components=menu_layout(entries))
    except Exception:
        await store.run(menu_store.delete_menu, message_id)
        raise
    await private(ctx, f"menu created. its id is `{message_id}`; use it to edit or delete the menu.")


async def load_menu(ctx, message_id):
    store = await bot.open_store()
    menu = await store.run(menu_store.get_menu, message_id.strip())
    if menu is None:
        await private(ctx, f"no role menu has the id `{message_id.strip()}`.")
    return menu


async def redraw(message_id, menu):
    await bot.client.edit_components(menu["channel_id"], message_id, menu_layout(menu["roles"]))


async def add_to_menu(ctx, args):
    message_id, typed = (args.split(None, 1) + ["", ""])[:2]
    menu = await load_menu(ctx, message_id) if typed.strip() else None
    if menu is None:
        if not typed.strip():
            await private(ctx, f"usage: `{bot.prefix}rolemenu add <menu id> <role>`")
        return
    found = find_role(typed)
    if found is None:
        await private(ctx, f"`{typed.strip()}` is not on the self-assignable list, so it cannot go in a menu.")
        return
    if found[1] in [role_id for _, role_id in menu["roles"]]:
        await private(ctx, f"`{found[0]}` is already in that menu.")
        return
    if len(menu["roles"]) >= MAX_MENU_ROLES:
        await private(ctx, f"a menu holds at most {MAX_MENU_ROLES} roles.")
        return
    store = await bot.open_store()
    await store.run(menu_store.add_role, message_id.strip(), found[0], found[1])
    menu["roles"].append(found)
    await redraw(message_id.strip(), menu)
    await private(ctx, f"added `{found[0]}` to the menu.")


async def remove_from_menu(ctx, args):
    message_id, typed = (args.split(None, 1) + ["", ""])[:2]
    menu = await load_menu(ctx, message_id) if typed.strip() else None
    if menu is None:
        if not typed.strip():
            await private(ctx, f"usage: `{bot.prefix}rolemenu remove <menu id> <role>`")
        return
    found = find_role(typed)
    in_menu = [entry for entry in menu["roles"] if found and entry[1] == found[1]]
    if not in_menu:
        await private(ctx, f"`{typed.strip()}` is not in that menu.")
        return
    if len(menu["roles"]) == 1:
        await private(ctx, f"a menu needs at least one role - use `{bot.prefix}rolemenu delete` to remove it.")
        return
    store = await bot.open_store()
    await store.run(menu_store.remove_role, message_id.strip(), found[1])
    menu["roles"].remove(in_menu[0])
    await redraw(message_id.strip(), menu)
    await private(ctx, f"removed `{found[0]}` from the menu.")


async def delete_menu(ctx, message_id):
    menu = await load_menu(ctx, message_id)
    if menu is None:
        return
    store = await bot.open_store()
    await store.run(menu_store.delete_menu, message_id.strip())
    try:
        await bot.client.delete_message(menu["channel_id"], message_id.strip())
    except ApiError as err:
        if not is_not_found(err):
            raise
    await private(ctx, "menu deleted.")


async def list_channel_menus(ctx):
    store = await bot.open_store()
    found = await store.run(menu_store.list_menus, ctx.channel_id)
    if not found:
        await private(ctx, "no role menus in this channel.")
        return
    await private(ctx, "\n".join(f"`{m}` - {t}{' (pick one)' if p else ''}" for m, t, p in found))


MENU_USAGE = "create [--one] <title> | <role>, <role> | add <menu id> <role> | remove <menu id> <role> | delete <menu id> | list"


@bot.command(name="rolemenu", help="Manage role menus (buttons on a message); needs Manage Roles", usage=MENU_USAGE, requires=Permissions.MANAGE_ROLES, requires_message="only someone with Manage Roles can manage role menus.")
async def rolemenu_cmd(ctx, args: str = ""):
    sub, rest = (args.split(None, 1) + ["", ""])[:2]
    handlers = {"create": create_menu, "add": add_to_menu, "remove": remove_from_menu, "delete": delete_menu}
    if sub.lower() == "list":
        await list_channel_menus(ctx)
    elif sub.lower() in handlers:
        await handlers[sub.lower()](ctx, rest)
    else:
        await private(ctx, f"usage: `{bot.prefix}rolemenu {MENU_USAGE}`")


async def toggle_role(interaction, member, menu, role_id):
    """Grants or revokes one menu role for the presser and returns the text to answer with."""
    name = name_of(role_id)
    held = set(member.role_ids)
    if role_id in held:
        await bot.space.revoke_role(member, role_id)
        return f"removed `{name}`."
    await bot.space.grant_role(member, role_id)
    dropped = []
    if menu["pick_one"]:
        for _, other in menu["roles"]:
            if other != role_id and other in held:
                await bot.space.revoke_role(member, other)
                dropped.append(f"`{name_of(other)}`")
    return f"added `{name}`." + (f" removed {', '.join(dropped)}." if dropped else "")


@bot.button(prefix=MENU_PREFIX)
async def on_menu_press(interaction):
    """The role comes from the stored menu, so a forged custom id can only name a role that menu already holds."""
    role_id = interaction.custom_id.removeprefix(MENU_PREFIX)
    store = await bot.open_store()
    menu = await store.run(menu_store.get_menu, interaction.message_id)
    if menu is None:
        await interaction.reply_ephemeral("this role menu no longer exists.")
        return
    if role_id not in [known for _, known in menu["roles"]]:
        await interaction.reply_ephemeral("that button is not part of this menu any more.")
        return
    if not self_assignable(role_id):
        await interaction.reply_ephemeral(f"`{name_of(role_id)}` is no longer offered as a self-service role, so I can't change it.")
        return
    member = await bot.space.resolve_member(interaction.user_id)
    try:
        text = await toggle_role(interaction, member, menu, role_id)
    except ApiError as err:
        if is_forbidden(err):
            text = await refusal_text(err, name_of(role_id), role_id)
        elif is_not_found(err):
            text = f"`{name_of(role_id)}` no longer exists in this space - ask an admin to take it off the menu."
        else:
            raise
    await interaction.reply_ephemeral(text)


@bot.event
async def on_connect():
    await post_listing()


def config_problem():
    if not ROLES:
        return "set SLIMM_ROLES"
    if unusable := unusable_role_names(ROLES):
        return f"SLIMM_ROLES has names that cannot be requested (a subcommand word or a case-insensitive repeat): {', '.join(unusable)}"
    return None


if __name__ == "__main__":
    bot.run_cli(check=config_problem)
