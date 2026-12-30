#!/usr/bin/env python3
"""Event-layer tests against FakeAsyncClient; run directly: python3 test_bot.py."""

import asyncio
import os
import subprocess
import sys
import time

import bot as automod
from slimbots.http import ApiError
from slimbots.permissions import Permissions
from slimbots.testing import FakeAsyncClient, handle_frame, human, mentions_in, run_module_tests, wire_bot

CHANNELS = [
    {"id": "c-chat", "name": "chat", "kind": "text", "category_id": "cat-1", "created_at": 0},
    {"id": "c-log", "name": "modlog", "kind": "text", "category_id": "cat-1", "created_at": 0},
]
USER = human("u1", "spammer", "Spammer")
MOD = human("u-mod", "mod", "Mod")
DEFAULTS = {name: getattr(automod, name) for name in (
    "FLOOD_MESSAGES", "MENTION_LIMIT", "LINK_POLICY", "LINK_DOMAINS", "NEW_MEMBER_HOURS", "WORDS", "WORD_CHANNELS", "LOG_CHANNEL", "FLOOD_SECONDS", "FLOOD_TIMEOUT", "MENTION_TIMEOUT",
)}
_counter = [0]


def setup(**config):
    for name, value in {**DEFAULTS, **config}.items():
        setattr(automod, name, value)
    automod._recent.clear()
    automod._exempt_cache.clear()
    automod._log_channel_id = None
    automod._checked_live.clear()
    automod._thread_parents.clear()
    client = FakeAsyncClient(me_id="bot-1")
    client.respond("GET", "/channels", CHANNELS)
    client.respond("GET", "/categories", [{"id": "cat-1", "name": "general"}])
    for user in (USER, MOD):
        client.respond("GET", f"/users/{user['id']}", user)
    client.respond("GET", "/users/u-mod", {**MOD, "role_ids": [], "top_role_position": 3})
    client.respond("GET", "/users/u1", {**USER, "top_role_position": None})
    automod.bot.channels = None
    automod.bot.me_id = "bot-1"
    wire_bot(automod.bot, client, db_name="automod.db")
    asyncio.run(automod.bot.space.refresh_channels())
    # The bot's own migration, so a Bot built without one fails every test that logs.
    asyncio.run(automod.bot.open_store(migrate=automod.bot._store_migrate))
    return client


def say(text, user_id="u1", channel="c-chat"):
    _counter[0] += 1
    frame = {"id": f"m{_counter[0]}", "channel_id": channel, "author_id": user_id, "content": text, "seq": _counter[0]}
    handle_frame(automod.bot, {"type": "message.created", "channel_id": channel, "message": frame})
    return frame["id"]


def deleted(client):
    return [p for m, p, _, _ in client.calls if m == "DELETE" and "/messages/" in p]


def timed_out(client):
    return [p for m, p, _, _ in client.calls if m == "PUT" and p.endswith("/timeout")]


def logged(client):
    return [s["content"] for s in client.sent if s["channel_id"] == "c-log"]


def test_every_rule_is_off_by_default_so_nothing_is_touched():
    client = setup()
    for _ in range(30):
        say("hello https://evil.example @a @b @c @d @e @f damn")
    assert deleted(client) == []
    assert timed_out(client) == []
    assert client.sent == []


def test_flood_times_the_member_out_and_deletes_the_tripping_message():
    client = setup(FLOOD_MESSAGES=3, LOG_CHANNEL="general/modlog")
    for _ in range(3):
        say("hi")
    assert deleted(client) == []
    tripped = say("hi")
    assert deleted(client) == [f"/channels/c-chat/messages/{tripped}"]
    assert timed_out(client) == ["/members/u1/timeout"]
    assert any(c[2] == {"duration_seconds": 300, "reason": "automod: flood"} for c in client.calls if c[0] == "PUT")
    assert "[flood]" in logged(client)[0]
    assert "!automod lift" in logged(client)[0]


def test_mention_spam_deletes_and_times_out():
    client = setup(MENTION_LIMIT=2)
    say("@a @b")
    assert deleted(client) == []
    say("@a @b @c")
    assert len(deleted(client)) == 1
    assert timed_out(client) == ["/members/u1/timeout"]


def test_deny_list_blocks_a_domain_and_its_subdomains_but_not_others():
    client = setup(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"])
    say("see https://www.evil.example/x?y=1")
    say("see (https://cdn.evil.example)")
    say("see https://good.example/evil.example")
    assert len(deleted(client)) == 2
    assert timed_out(client) == []
    notices = [s["content"] for s in client.sent if "removed by automod (link)" in s["content"]]
    assert notices and all(mentions_in(notice) == {USER["username"]} for notice in notices), notices


def test_allow_list_blocks_every_link_that_is_not_listed():
    client = setup(LINK_POLICY="allow", LINK_DOMAINS=["good.example"])
    say("https://good.example/a and www.good.example")
    assert deleted(client) == []
    say("https://other.example")
    assert len(deleted(client)) == 1


def joined_ago(hours):
    return {**USER, "created_at": int((time.time() - hours * 3600) * 1000)}


def test_a_recent_joiner_cannot_post_links_but_an_old_member_can():
    client = setup(NEW_MEMBER_HOURS=24)
    client.respond("GET", "/users/u1", joined_ago(1))
    say("https://anything.example")
    assert len(deleted(client)) == 1
    say("no link here")
    assert len(deleted(client)) == 1
    client2 = setup(NEW_MEMBER_HOURS=24)
    client2.respond("GET", "/users/u1", joined_ago(48))
    say("https://anything.example")
    assert deleted(client2) == []


def test_new_member_status_comes_from_the_server_so_a_restart_keeps_it():
    client = setup(NEW_MEMBER_HOURS=24)
    client.respond("GET", "/users/u1", joined_ago(2))
    automod.bot.space.members.clear()
    say("https://anything.example")
    assert len(deleted(client)) == 1, "a member who joined before this process started is still new"


def test_a_member_without_a_join_time_is_not_treated_as_new():
    client = setup(NEW_MEMBER_HOURS=24)
    say("https://anything.example")
    assert deleted(client) == []


def test_word_list_matches_whole_words_only_and_can_be_limited_to_channels():
    client = setup(WORDS=["damn"], WORD_CHANNELS=["chat"])
    say("well, Damn!")
    say("damnation")
    assert len(deleted(client)) == 1
    client = setup(WORDS=["damn"], WORD_CHANNELS=["modlog"])
    say("damn")
    assert deleted(client) == []


def test_moderators_and_bots_are_exempt():
    client = setup(MENTION_LIMIT=1)
    member = automod.bot.space._make_member({**MOD, "role_ids": []})
    member._base_permissions = Permissions.MANAGE_MESSAGES
    automod.bot.space.members["u-mod"] = member
    say("@a @b @c", user_id="u-mod")
    client.respond("GET", "/users/u-bot", {**USER, "id": "u-bot", "is_bot": True})
    say("@a @b @c", user_id="u-bot")
    assert deleted(client) == []


def test_a_refused_action_is_logged_with_the_permission_hint_not_swallowed():
    client = setup(MENTION_LIMIT=1, LOG_CHANNEL="modlog")
    client.respond("PUT", "/members/u1/timeout", ApiError(403, "forbidden"))
    say("@a @b")
    text = logged(client)[0]
    assert "message deleted" in text
    assert "timed out 300s refused (403)" in text
    assert "KICK_MEMBERS" in text


def test_a_refused_delete_with_no_timeout_logs_that_no_action_was_taken():
    client = setup(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"], LOG_CHANNEL="modlog")
    message_id = "m-refused"
    client.respond("DELETE", f"/channels/c-chat/messages/{message_id}", ApiError(403, "forbidden"))
    frame = {"id": message_id, "channel_id": "c-chat", "author_id": "u1", "content": "https://evil.example", "seq": 1}
    handle_frame(automod.bot, {"type": "message.created", "channel_id": "c-chat", "message": frame})
    text = logged(client)[0]
    assert "no action taken" in text
    assert "message deleted refused (403)" in text


def _spam_link_with_refused_delete(client):
    client.respond("DELETE", "/channels/c-chat/messages/m-refused", ApiError(403, "forbidden"))
    frame = {"id": "m-refused", "channel_id": "c-chat", "author_id": "u1", "content": "https://evil.example", "seq": 1}
    handle_frame(automod.bot, {"type": "message.created", "channel_id": "c-chat", "message": frame})


def test_no_removed_notice_is_posted_when_the_delete_was_refused():
    client = setup(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"], LOG_CHANNEL="modlog")
    _spam_link_with_refused_delete(client)
    assert [s["content"] for s in client.sent if s["channel_id"] == "c-chat"] == []


def test_a_failing_notice_send_still_reaches_the_modlog():
    client = setup(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"], LOG_CHANNEL="modlog")
    orig = client.call

    async def call(method, path, body=None, **kw):
        if method == "POST" and path == "/channels/c-chat/messages":
            raise ApiError(403, "forbidden")
        return await orig(method, path, body, **kw)

    client.call = call
    frame = {"id": "m-ok", "channel_id": "c-chat", "author_id": "u1", "content": "https://evil.example", "seq": 1}
    handle_frame(automod.bot, {"type": "message.created", "channel_id": "c-chat", "message": frame})
    assert logged(client), "modlog never written"


def test_no_log_channel_configured_means_no_log_post():
    client = setup(MENTION_LIMIT=1)
    say("@a @b")
    assert logged(client) == []


def test_lift_needs_kick_members_and_calls_the_route():
    client = setup()
    automod.bot.space.members["u1"] = automod.bot.space._make_member(USER)
    mod = automod.bot.space._make_member({**MOD, "role_ids": []})
    automod.bot.space.members["u-mod"] = mod
    msg = {"id": "cmd", "channel_id": "c-chat", "author_id": "u-mod", "content": "!automod lift @spammer", "seq": 1}
    asyncio.run(automod.bot.process_message(msg))
    assert "Kick Members" in client.sent[-1]["content"]
    assert timed_out(client) == []
    mod._base_permissions = Permissions.KICK_MEMBERS
    asyncio.run(automod.bot.process_message(msg))
    assert ("DELETE", "/members/u1/timeout") in [(m, p) for m, p, _, _ in client.calls]


def test_lift_refuses_a_member_at_or_above_the_invoker_on_the_ladder():
    client = setup()
    automod.bot.space.members["u1"] = automod.bot.space._make_member(USER)
    mod = automod.bot.space._make_member({**MOD, "role_ids": []})
    mod._base_permissions = Permissions.KICK_MEMBERS
    automod.bot.space.members["u-mod"] = mod
    client.respond("GET", "/users/u-mod", {**MOD, "role_ids": [], "top_role_position": 3})
    msg = {"id": "cmd", "channel_id": "c-chat", "author_id": "u-mod", "content": "!automod lift @spammer", "seq": 1}
    for position in (3, 8):
        client.respond("GET", "/users/u1", {**USER, "top_role_position": position})
        asyncio.run(automod.bot.process_message(msg))
        assert "outranks" in client.sent[-1]["content"]
    client.respond("GET", "/users/u1", USER)
    asyncio.run(automod.bot.process_message(msg))
    assert "cannot read" in client.sent[-1]["content"]
    assert ("DELETE", "/members/u1/timeout") not in [(m, p) for m, p, _, _ in client.calls]
    client.respond("GET", "/users/u1", {**USER, "top_role_position": 2})
    asyncio.run(automod.bot.process_message(msg))
    assert ("DELETE", "/members/u1/timeout") in [(m, p) for m, p, _, _ in client.calls]


def test_the_log_and_usage_hint_name_the_configured_prefix():
    client = setup(FLOOD_MESSAGES=3, LOG_CHANNEL="general/modlog")
    original, automod.bot.prefix = automod.bot.prefix, "?"
    try:
        for _ in range(4):
            say("hi")
        asyncio.run(automod.bot.process_message({"id": "cmd", "channel_id": "c-chat", "author_id": "u1", "content": "?automod lift", "seq": 1}))
    finally:
        automod.bot.prefix = original
    assert "`?automod lift " in logged(client)[0]
    assert "try `?automod lift @member`." in client.sent[-1]["content"]


def test_an_unlisted_subcommand_is_refused_with_the_choices():
    client = setup()
    asyncio.run(automod.bot.process_message({"id": "cmd", "channel_id": "c-chat", "author_id": "u1", "content": "!automod nonsense", "seq": 1}))
    assert "`sub` must be one of: rules, stats, lift" in client.ephemerals[-1]["content"]


def test_a_message_from_an_author_the_server_cannot_resolve_is_left_alone():
    client = setup(WORDS=["damn"])
    client.respond("GET", "/users/ghost", ApiError(404, {"error": "not found"}))
    say("damn", user_id="ghost")
    assert deleted(client) == []
    say("damn")
    assert len(deleted(client)) == 1


def permission_reads(client, user_id):
    return [p for m, p, _, _ in client.calls if m == "GET" and p == f"/members/{user_id}/permissions"]


def without_role_read(client, user_id, bits):
    automod.bot.space.roles_readable = False
    automod.bot.permissions_readable = True
    client.respond("GET", f"/members/{user_id}/permissions", {"user_id": user_id, "permissions": int(bits)})


def test_a_moderator_stays_exempt_when_the_bot_cannot_read_roles():
    client = setup(MENTION_LIMIT=1)
    without_role_read(client, "u-mod", Permissions.MANAGE_MESSAGES)
    say("@a @b @c", user_id="u-mod")
    assert deleted(client) == [], "a moderator was moderated because the role table was unreadable"
    without_role_read(client, "u1", 0)
    say("@a @b @c")
    assert len(deleted(client)) == 1


def test_the_exemption_read_is_reused_until_a_role_frame_says_it_changed():
    client = setup(MENTION_LIMIT=1)
    without_role_read(client, "u-mod", Permissions.MANAGE_MESSAGES)
    say("hi", user_id="u-mod")
    say("hi again", user_id="u-mod")
    assert len(permission_reads(client, "u-mod")) == 1, "every message re-read the permissions route"
    client.respond("GET", "/members/u-mod/permissions", {"user_id": "u-mod", "permissions": 0})
    handle_frame(automod.bot, {"type": "member.role_changed", "user_id": "u-mod", "role_id": "mods"})
    say("@a @b @c", user_id="u-mod")
    assert len(deleted(client)) == 1, "a demoted moderator kept the exemption"


def test_the_space_owner_is_never_moderated_whatever_their_roles():
    client = setup(MENTION_LIMIT=1)
    client.respond("GET", "/users/u-own", human("u-own", "own", "Own", role_ids=[], is_owner=True))
    automod.bot.space.roles_readable = True
    say("@a @b @c", user_id="u-own")
    assert deleted(client) == [] and timed_out(client) == []


CLIENT_LINKIFIED = (
    "[click](https://evil.example)", "a,https://evil.example", "see:https://evil.example/x", "https://evil.example./p",
    "(https://evil.example/p)", "plain https://evil.example/p", "<https://evil.example>", "x\u200bhttps://evil.example",
    "https://evil.example:8443/p", "https://user@evil.example/p", "https://EVIL.example/p", "ok.https://evil.example", "https://evil.\u200bexample/p",
)


def test_a_deny_list_catches_every_way_of_writing_a_url_the_client_still_links():
    for text in CLIENT_LINKIFIED:
        client = setup(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"])
        say(text)
        assert len(deleted(client)) == 1, f"not caught: {text!r} -> hosts {automod.link_domains(text)}"


def test_an_allow_list_treats_a_trailing_dot_host_as_the_listed_one():
    client = setup(LINK_POLICY="allow", LINK_DOMAINS=["good.example"])
    say("https://good.example./fine")
    assert deleted(client) == []
    say("a,https://other.example/x")
    assert len(deleted(client)) == 1


def test_a_url_that_is_not_a_link_in_the_client_is_not_one_here_either():
    assert automod.link_domains("nothttps://evil.example and no link at all") == []
    assert automod.link_domains("see https://good.example/a?next=https://evil.example") == ["good.example"]


def test_a_hidden_character_inside_a_listed_word_does_not_hide_it():
    client = setup(WORDS=["badword"])
    say("that is bad\u200bword")
    say("bad\u2060word.")
    assert len(deleted(client)) == 2



def edit(message_id, text, user_id="u1", channel="c-chat"):
    _counter[0] += 1
    frame = {"id": message_id, "channel_id": channel, "author_id": user_id, "content": text, "seq": _counter[0]}
    handle_frame(automod.bot, {"type": "message.edited", "channel_id": channel, "seq": _counter[0], "message": frame})


def test_glued_and_role_mentions_count_toward_the_limit_like_the_server_reads_them():
    for text in ("@ann@bob@cal", "@ann,@bob,@cal", "(@ann)(@bob)(@cal)", "@ann @[Core Team] @[mods]"):
        client = setup(MENTION_LIMIT=2)
        say(text)
        assert len(deleted(client)) == 1, f"not caught: {text!r} counted {automod.mention_count(text)}"


def test_mentions_inside_code_or_escaped_do_not_count():
    fenced = "```python\n@dataclass\n@property\n@staticmethod\n@override\n```"
    for text in (fenced, "use `@a` `@b` `@c` here", "\\@ann \\@bob \\@cal", "@ @ @ @é @-x"):
        client = setup(MENTION_LIMIT=2)
        say(text)
        assert deleted(client) == [], f"false positive: {text!r} counted {automod.mention_count(text)}"
        assert timed_out(client) == []


def test_an_unclosed_fence_or_backtick_is_prose_so_its_mentions_count():
    assert automod.mention_count("```\n@a @b @c") == 3
    assert automod.mention_count("a ` @a @b @c") == 3
    assert automod.mention_count("``` \n@a\n```\n@b `@c` @d") == 2


def test_editing_a_clean_message_into_a_blocked_link_removes_it():
    client = setup(LINK_POLICY="allow", LINK_DOMAINS=["good.example"])
    message_id = say("hi")
    assert deleted(client) == []
    edit(message_id, "now https://evil.example/login")
    assert deleted(client) == [f"/channels/c-chat/messages/{message_id}"]
    assert any("removed by automod (link)" in s["content"] for s in client.sent)


def test_editing_in_a_listed_word_or_a_mention_wall_is_caught():
    client = setup(WORDS=["damn"], MENTION_LIMIT=2)
    edit(say("fine"), "well damn")
    assert len(deleted(client)) == 1
    edit(say("fine"), "@a@b@c")
    assert len(deleted(client)) == 2
    assert timed_out(client) == ["/members/u1/timeout"]


def test_an_edit_never_counts_toward_flood_and_moderators_may_edit_freely():
    client = setup(FLOOD_MESSAGES=1, MENTION_LIMIT=1)
    message_id = say("hi")
    for n in range(5):
        edit(message_id, f"hi again {n}")
    assert deleted(client) == []
    member = automod.bot.space._make_member({**MOD, "role_ids": []})
    member._base_permissions = Permissions.MANAGE_MESSAGES
    automod.bot.space.members["u-mod"] = member
    edit("m-mod", "@a @b @c", user_id="u-mod")
    assert deleted(client) == []


def test_mentions_are_counted_as_the_server_reads_them_around_code():
    names = "@a @b @c @d @e @f"
    for text in (
        f"\\` {names} `", f"@[x`y] {names} `", f"```\ncode```\n{names}", f"```py\ncode```\n{names}",
    ):
        client = setup(MENTION_LIMIT=5)
        say(text)
        assert len(deleted(client)) == 1, repr(text)
    client = setup(MENTION_LIMIT=5)
    say(f"```quoted words\n{names}\n```")
    assert deleted(client) == []


def test_a_listed_word_is_found_between_marks_and_punctuation():
    texts = (
        "**damn**", "_damn_", "~~damn~~", "||damn||", "`damn`", "damn/x", "damn,hello", "damn-x", "da**mn**", "well\ndamn", "hello\tdamn",
        "'damn'", "(Damn)",
    )
    for text in texts:
        client = setup(WORDS=["damn"])
        say(text)
        assert len(deleted(client)) == 1, repr(text)
    for text in ("damnation", "goddamn", "da mn"):
        client = setup(WORDS=["damn"])
        say(text)
        assert deleted(client) == [], repr(text)


def test_a_listed_phrase_and_a_listed_emoji_match():
    for text in ("you total  FOOL", "you, total fool!"):
        client = setup(WORDS=["total fool"])
        say(text)
        assert len(deleted(client)) == 1, repr(text)
    client = setup(WORDS=["total fool"])
    say("totally foolish")
    assert deleted(client) == []
    client = setup(WORDS=["\U0001f346"])
    say("look \U0001f346!")
    assert len(deleted(client)) == 1


def test_a_thread_follows_the_word_rule_of_the_channel_it_hangs_off():
    client = setup(WORDS=["damn"], WORD_CHANNELS=["chat"])
    client.respond("GET", "/channels/t1/thread-parent", {"parent_channel_id": "c-chat", "parent_channel_name": "Chat"})
    say("damn", channel="t1")
    say("damn", channel="t1")
    assert len(deleted(client)) == 2
    assert len([c for c in client.calls if c[1] == "/channels/t1/thread-parent"]) == 1
    client.respond("GET", "/channels/t2/thread-parent", {"parent_channel_id": "c-log", "parent_channel_name": "modlog"})
    say("damn", channel="t2")
    assert len(deleted(client)) == 2


def configured(**config):
    setup(**config)
    return automod.settings_problem()


def test_a_setting_that_would_switch_a_rule_off_stops_the_start():
    assert configured() is None
    assert configured(LINK_POLICY="deny", LINK_DOMAINS=["evil.example"], FLOOD_MESSAGES=5, WORDS=["damn"]) is None
    for name, config in (
        ("AUTOMOD_LINK_POLICY", {"LINK_POLICY": "block"}),
        ("AUTOMOD_LINK_DOMAINS", {"LINK_POLICY": "deny"}),
        ("AUTOMOD_LINK_DOMAINS", {"LINK_POLICY": "deny", "LINK_DOMAINS": ["https://"]}),
        ("AUTOMOD_WORDS", {"WORDS": ["!!!"]}),
    ):
        problem = configured(**config)
        assert problem and name in problem, (config, problem)


def test_a_number_that_would_switch_a_rule_off_stops_the_start_and_every_one_is_named():
    wrong = {"AUTOMOD_FLOOD_SECONDS": "0", "AUTOMOD_MENTION_LIMIT": "-1", "AUTOMOD_FLOOD_TIMEOUT": str(40 * 86400)}
    env = {**os.environ, "SLIMM_URL": "http://127.0.0.1:9", "SLIMM_BOT_TOKEN": "t", **wrong}
    ended = subprocess.run([sys.executable, automod.__file__], env=env, capture_output=True, text=True, timeout=60)
    assert ended.returncode == 1
    for name in wrong:
        assert f"{name} must be" in ended.stderr, ended.stderr


def test_a_domain_written_as_an_address_still_matches():
    for written in ("www.evil.example", "https://evil.example/", "*.evil.example", "Evil.Example."):
        client = setup(LINK_POLICY="deny", LINK_DOMAINS=[written])
        say("https://evil.example/x")
        assert len(deleted(client)) == 1, written
        client = setup(LINK_POLICY="allow", LINK_DOMAINS=[written])
        say("https://evil.example/x")
        assert deleted(client) == [], written


def test_a_word_channel_may_be_written_with_a_hash_or_its_category():
    for written in ("#chat", "general/chat"):
        client = setup(WORDS=["damn"], WORD_CHANNELS=[written])
        say("damn")
        assert len(deleted(client)) == 1, written


def test_the_rules_name_a_word_channel_that_does_not_exist():
    client = setup(WORDS=["damn"], WORD_CHANNELS=["chta"])
    asyncio.run(automod.bot.process_message({"id": "cmd", "channel_id": "c-chat", "author_id": "u1", "content": "!automod rules", "seq": 1}))
    assert "no channel called chta" in client.sent[-1]["content"]


def missed(client, text, message_id="m-missed", age_seconds=60):
    """A message handed over from the backlog after a reconnect."""
    message = {
        "id": message_id, "channel_id": "c-chat", "author_id": "u1", "content": text, "seq": 1,
        "created_at": int((time.time() - age_seconds) * 1000),
    }
    automod.bot._replayed_ids.add(message_id)
    try:
        asyncio.run(automod.bot.process_message(message))
    finally:
        automod.bot._replayed_ids.clear()


def test_a_message_posted_while_away_is_removed_without_a_late_timeout():
    client = setup(MENTION_LIMIT=1, LOG_CHANNEL="modlog")
    missed(client, "@a @b")
    assert deleted(client) == ["/channels/c-chat/messages/m-missed"]
    assert timed_out(client) == []
    assert "[mention-spam]" in logged(client)[0]


def test_an_old_or_already_checked_message_from_the_backlog_is_left_alone():
    client = setup(WORDS=["damn"])
    missed(client, "damn", age_seconds=2 * 86400)
    assert deleted(client) == []
    message_id = say("damn")
    missed(client, "damn", message_id=message_id)
    assert len(deleted(client)) == 1


def test_the_backlog_never_counts_toward_flood():
    client = setup(FLOOD_MESSAGES=1)
    for n in range(4):
        missed(client, "hi", message_id=f"b{n}")
    assert deleted(client) == []


def test_a_new_log_channel_is_found_after_the_old_one_was_deleted():
    client = setup(MENTION_LIMIT=1, LOG_CHANNEL="modlog")
    say("@a @b")
    client.respond("POST", "/channels/c-log/messages", ApiError(404, {"error": "channel not found"}))
    client.respond("GET", "/channels", [CHANNELS[0], {**CHANNELS[1], "id": "c-log2"}])
    say("@a @b")
    assert [s for s in client.sent if s["channel_id"] == "c-log2"]


def test_lift_answers_even_when_the_log_cannot_be_written():
    client = setup(LOG_CHANNEL="modlog")
    client.respond("POST", "/channels/c-log/messages", ApiError(403, {"error": "forbidden"}))
    mod = automod.bot.space._make_member({**MOD, "role_ids": []})
    mod._base_permissions = Permissions.KICK_MEMBERS
    automod.bot.space.members["u-mod"] = mod
    automod.bot.space.members["u1"] = automod.bot.space._make_member(USER)
    client.respond("GET", "/users/u1", {**USER, "top_role_position": 2})
    asyncio.run(automod.bot.process_message({"id": "cmd", "channel_id": "c-chat", "author_id": "u-mod", "content": "!automod lift @spammer", "seq": 1}))
    assert [s for s in client.sent if s["channel_id"] == "c-chat" and "can speak again" in s["content"]]


if __name__ == "__main__":
    run_module_tests(globals())
