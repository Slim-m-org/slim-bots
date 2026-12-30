#!/usr/bin/env python3
"""Template bot: a typed command, a button, a private reply and durable state; see README.md."""

import sqlite3

from slimbots import Bot, Button, Permissions, rows


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS votes (message_id TEXT, user_id TEXT, choice TEXT, PRIMARY KEY (message_id, user_id))")


bot = Bot(prefix="!", default_data_path="template.db", store_migrate=init_db)

MAX_QUESTION = bot.setting("TEMPLATE_MAX_QUESTION", 200, type=int, minimum=1)

CHOICES = ("yes", "no")


def record(conn, message_id, user_id, choice):
    conn.execute(
        "INSERT INTO votes (message_id, user_id, choice) VALUES (?, ?, ?) "
        "ON CONFLICT(message_id, user_id) DO UPDATE SET choice = excluded.choice",
        (message_id, user_id, choice),
    )


def counts_of(conn, message_id):
    found = conn.execute("SELECT choice, COUNT(*) FROM votes WHERE message_id = ? GROUP BY choice", (message_id,)).fetchall()
    return {choice: n for choice, n in found}


def forget(conn, user_id):
    conn.execute("DELETE FROM votes WHERE user_id = ?", (user_id,))


@bot.command(name="vote", help="ask a yes/no question with buttons", usage="<question>", cooldown=5)
async def vote(ctx, question: str):
    if len(question) > MAX_QUESTION:
        await ctx.reply_ephemeral(f"keep the question under {MAX_QUESTION} characters.", public_fallback=True)
        return
    buttons = [Button(choice.title(), f"vote:{choice}", style="primary" if choice == "yes" else "secondary") for choice in CHOICES]
    await ctx.reply(question, components=rows(buttons))


@bot.button(prefix="vote:")
async def on_vote(interaction):
    choice = interaction.custom_id.removeprefix("vote:")
    if choice not in CHOICES:
        await interaction.ack()
        return
    await bot.store.run(record, interaction.message_id, interaction.user_id, choice)
    await interaction.reply_ephemeral(f"counted: {choice}. press again to change it.")


@bot.command(
    name="tally", help="show the running count for a question's message", usage="<message id>",
    requires=Permissions.MANAGE_MESSAGES, requires_message="only someone with Manage Messages can read a tally.",
)
async def tally(ctx, message_id: str):
    counts = await bot.store.run(counts_of, message_id)
    await ctx.reply(", ".join(f"{choice}: {counts.get(choice, 0)}" for choice in CHOICES))


@bot.event
async def on_member_deleted(frame):
    await bot.store.run(forget, frame["user_id"])
    bot.log.info("forgot the votes of a deleted account")


if __name__ == "__main__":
    bot.run_cli()
