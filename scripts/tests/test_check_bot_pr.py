import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import check_bot_pr as c  # noqa: E402


def make_bot(root: Path, name: str, *, files=("test_bot.py", "README.md"), req="slim-m>=0.5.2\n", code="print(1)\n") -> Path:
    d = root / "bots" / name
    d.mkdir(parents=True)
    for f in files:
        (d / f).write_text("x\n")
    if req is not None:
        (d / "requirements.txt").write_text(req)
    (d / "bot.py").write_text(code)
    return d


def test_complete_bot_passes(tmp_path):
    assert c.check_bot(make_bot(tmp_path, "ok")) == []


@pytest.mark.parametrize("missing", ["test_bot.py", "README.md"])
def test_missing_file_fails(tmp_path, missing):
    files = tuple(f for f in ("test_bot.py", "README.md") if f != missing)
    problems = c.check_bot(make_bot(tmp_path, "b", files=files))
    assert problems == [f"bots/b/{missing} is missing"]


def test_missing_requirements_fails(tmp_path):
    assert c.check_bot(make_bot(tmp_path, "b", req=None)) == ["bots/b/requirements.txt is missing"]


def test_ping_needs_a_test_bot_like_every_other_bot(tmp_path):
    assert c.check_bot(make_bot(tmp_path, "ping", files=("README.md",), req="websockets>=12\n")) == ["bots/ping/test_bot.py is missing"]


def test_pin_below_feature_version_fails(tmp_path):
    bot = make_bot(tmp_path, "b", req="slim-m>=0.3.0\n", code="await session.unpublish_screen_share()\n")
    (problem,) = c.check_bot(bot)
    assert "needs >=0.5.1" in problem
    assert "pins slim-m>=0.3.0" in problem


def test_pin_at_feature_version_passes(tmp_path):
    bot = make_bot(tmp_path, "b", req="slim-m>=0.5.1\n", code="await session.unpublish_screen_share()\n")
    assert c.check_bot(bot) == []


@pytest.mark.parametrize(
    "code",
    [
        "await ctx.reply_ephemeral('hi', embed=Embed(title='x'))\n",
        "await ctx.reply_ephemeral(\n    'hi',\n    attachment_ids=ids,\n)\n",
        "await client.send_ephemeral_to_press(c, i, '', embeds=[e])\n",
    ],
)
def test_private_reply_embeds_and_files_need_0_9_3(tmp_path, code):
    bot = make_bot(tmp_path, "b", req="slim-m>=0.9.2\n", code=code)
    (problem,) = c.check_bot(bot)
    assert "needs >=0.9.3" in problem
    bot = make_bot(tmp_path, "b2", req="slim-m>=0.9.3\n", code=code)
    assert c.check_bot(bot) == []


def test_a_plain_private_reply_keeps_its_old_floor(tmp_path):
    bot = make_bot(tmp_path, "b", req="slim-m>=0.6.0\n", code="await ctx.reply_ephemeral('hi')\n")
    assert c.check_bot(bot) == []


def test_bare_slim_m_counts_as_no_floor(tmp_path):
    bot = make_bot(tmp_path, "b", req="slim-m\n", code="Bot(listen_voice_chats=True)\n")
    assert len(c.check_bot(bot)) == 1


def test_unlisted_slim_m_fails_when_feature_used(tmp_path):
    bot = make_bot(tmp_path, "b", req="httpx>=0.27\n", code="Bot(listen_voice_chats=True)\n")
    assert "does not list slim-m" in c.check_bot(bot)[0]


def test_feature_in_comment_or_string_is_ignored(tmp_path):
    code = '# uses unpublish_screen_share later\nx = "listen_voice_chats"\n"""mention_commands"""\n'
    assert c.check_bot(make_bot(tmp_path, "b", req="slim-m>=0.3.0\n", code=code)) == []


def test_test_files_do_not_count_as_use(tmp_path):
    bot = make_bot(tmp_path, "b", req="slim-m>=0.3.0\n")
    (bot / "test_extra.py").write_text("session.unpublish_screen_share()\n")
    assert c.check_bot(bot) == []


def test_commented_pin_line_is_skipped():
    assert c.pinned_floor("# slim-m>=9.0\nslim-m>=0.5.2\n") == (0, 5, 2)


def test_a_bot_importing_a_sibling_package_needs_the_siblings_floor(tmp_path):
    shared = tmp_path / "bots" / "shared"
    shared.mkdir(parents=True)
    (shared / "mod.py").write_text("from slimbots import ApiError, style\n")
    low = make_bot(tmp_path, "low", req="slim-m>=0.13.0\n", code="from shared import mod\n")
    ok = make_bot(tmp_path, "ok", req="slim-m>=0.15.0\n", code="from shared import mod\n")
    alone = make_bot(tmp_path, "alone", req="slim-m>=0.13.0\n", code="import json\n")
    assert any("slimbots.style" in p for p in c.check_bot(low))
    assert c.check_bot(ok) == [] and c.check_bot(alone) == []


def test_a_bots_own_file_is_not_the_bot_of_the_same_name(tmp_path):
    make_bot(tmp_path, "youtube", req="slim-m>=0.32.0\n", code="bot.log.info('')\n")
    feeds = make_bot(tmp_path, "feeds", req="slim-m>=0.13.0\n", code="import youtube\n")
    (feeds / "youtube.py").write_text("import json\n")
    assert c.check_bot(feeds) == []


def test_changed_bots_includes_dependents_of_a_changed_sibling(tmp_path):
    for name, code in (("shared", "x = 1\n"), ("user", "from shared import mod\n"), ("other", "import json\n")):
        make_bot(tmp_path, name, code=code)
    assert c.dependents(tmp_path / "bots", {"shared"}) == ["shared", "user"]


def test_changed_bots_lists_only_touched_dirs(tmp_path):
    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    make_bot(tmp_path, "old")
    git("add", ".")
    git("commit", "-qm", "base")
    git("update-ref", "refs/remotes/origin/main", "main")
    git("checkout", "-qb", "feature")
    make_bot(tmp_path, "new")
    (tmp_path / "README.md").write_text("top\n")
    git("add", ".")
    git("commit", "-qm", "change")
    assert c.changed_bots("origin/main", tmp_path) == ["new"]


@pytest.mark.parametrize("ref", ["--output=/tmp/x", "-h", "main..evil", "a b", "", "main;rm", "$(x)", "--", "nonexistent"])
def test_hostile_or_unknown_base_refused(ref):
    with pytest.raises(ValueError):
        c.changed_bots(ref)


def test_option_like_base_is_never_run_as_a_git_option(tmp_path):
    with pytest.raises(ValueError):
        c.resolve_base("--output=" + str(tmp_path / "pwned"), tmp_path)
    assert not (tmp_path / "pwned").exists()


def test_resolve_base_returns_a_sha_for_a_real_ref(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], cwd=tmp_path, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "main"], cwd=tmp_path, check=True)
    assert c.SHA.fullmatch(c.resolve_base("origin/main", tmp_path))


def test_local_branch_is_not_an_allowed_base(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], cwd=tmp_path, check=True)
    with pytest.raises(ValueError, match="remote-tracking"):
        c.resolve_base("main", tmp_path)


def test_main_rejects_option_like_base():
    with pytest.raises(SystemExit) as exc:
        c.main(["--base=--output=/tmp/x"])
    assert exc.value.code == 2


@pytest.mark.parametrize("code", [
    "member = await bot.space.find_member(author_id)\n",
    'ROUTES = bot.setting("ROUTES", {}, type=dict)\n',
    'AUTOPLAY = bot.setting("AUTOPLAY", False, type=bool)\n',
])
def test_the_0_8_features_need_a_0_8_pin(tmp_path, code):
    (problem,) = c.check_bot(make_bot(tmp_path, "b", req="slim-m>=0.7.1\n", code=code))
    assert "needs >=0.8.0" in problem
    assert c.check_bot(make_bot(tmp_path / "ok", "b", req="slim-m>=0.8.0\n", code=code)) == []


@pytest.mark.parametrize("needed, code", [
    ("0.11.0", "@bot.call_control('pick', 'Pick', options=[('a', 'A'), ('b', 'B')])\n"),
    ("0.11.0", "bot.call_control(\n    'pick',\n    'Pick',\n    options=opts,\n)\n"),
    ("0.12.0", "await bot.update_call_control('play', icon='pause')\n"),
    ("0.16.0", "await client.set_watch_session(ch, item_id=i, direct_play=offer)\n"),
    ("0.16.0", "await client.set_watch_session(\n    ch,\n    item_id=i,\n    direct_play=offer,\n)\n"),
    ("0.17.0", "data = await bot.client.download(path, max_bytes=5)\n"),
    ("0.17.0", "except ResponseTooLarge:\n    pass\n"),
    ("0.18.0", "@bot.command(suggest={'mode': ('a', 'b')})\nasync def f(ctx, mode): ...\n"),
    ("0.18.0", "@group.command(\n    name='x',\n    suggest={'mode': MODES},\n)\nasync def f(ctx, mode): ...\n"),
    ("0.18.0", "ids = await canvas.place_many(objects)\n"),
    ("0.18.0", "except BatchUnavailable:\n    pass\n"),
    ("0.19.0", "bot = Bot(max_replay_age=None)\n"),
    ("0.19.0", "if ctx.replayed:\n    return\n"),
    ("0.19.0", "if bot.is_replay(message):\n    return\n"),
    ("0.20.0", "voice_session.on_disconnect(lambda: session.stop(reason='gone'))\n"),
    ("0.21.0", "answer = await service.peek(url, size=512)\n"),
    ("0.21.0", "panel = JsonService('pve', url, ssl_context=context)\n"),
    ("0.21.0", "source = await publish_microphone(session, max_bitrate=1, audio_queue_ms=100)\n"),
    ("0.21.0", "service = JsonService('pic', timeout=15, total_timeout=30)\n"),
    ("0.22.0", "await client.set_watch_session(ch, item_id=i, provider='youtube')\n"),
])
def test_the_0_11_to_0_22_features_need_their_release(tmp_path, needed, code):
    below = ".".join(map(str, (c.parse_version(needed)[0], c.parse_version(needed)[1] - 1, 0)))
    (problem,) = c.check_bot(make_bot(tmp_path, "b", req=f"slim-m>={below}\n", code=code))
    assert f"needs >={needed}" in problem
    assert c.check_bot(make_bot(tmp_path / "ok", "b", req=f"slim-m>={needed}\n", code=code)) == []


@pytest.mark.parametrize("code", [
    "await client.try_send(channel, text)\n",
    "bot.log.info(text)\n",
    "bot = Bot(one_channel=True)\n",
    "bot.background(serve(), name=name, once=True)\n",
    "EVERY = bot.setting('EVERY', 60, type=int, minimum=5)\n",
    "await ctx.send_poll(question, options)\n",
    "page = await bot.client.history(channel)\n",
    "if await interaction.author_can(Permissions.SPEAK):\n    pass\n",
    "@bot.event\nasync def on_voice_join(event):\n    pass\n",
    "await ctx.reply(text, components=buttons)\n",
    "await ctx.reply_ephemeral(text, public_fallback='ask me again')\n",
])
def test_the_0_32_features_need_a_0_32_pin(tmp_path, code):
    (problem,) = c.check_bot(make_bot(tmp_path, "b", req="slim-m>=0.31.0\n", code=code))
    assert "needs >=0.32.0" in problem
    assert c.check_bot(make_bot(tmp_path / "ok", "b", req="slim-m>=0.32.0\n", code=code)) == []


@pytest.mark.parametrize("code", [
    "await ctx.reply_ephemeral(text, public_fallback=True)\n",
    "store.history(user)\n",
    "downloader.download(url)\n",
    "await httpx_client.download(url)\n",
    "suggest = pick_one(words)\n",
    "name = 'suggest='\n",
    "self.direct_play = None\n",
    "replayed = 0\n",
    "self.on_disconnected = None\n",
    "top = stack.peek()\n",
    "self.ssl_context_cache = None\n",
])
def test_lookalike_names_do_not_demand_a_newer_pin(tmp_path, code):
    assert c.check_bot(make_bot(tmp_path, "b", req="slim-m>=0.10.0\n", code=code)) == []


def changelog_minors() -> set[tuple[int, int]]:
    headings = re.findall(r"^## (\d+)\.(\d+)\.\d+", (c.ROOT / "slimbots" / "CHANGELOG.md").read_text(), re.MULTILINE)
    return {(int(major), int(minor)) for major, minor in headings}


def test_every_changelog_minor_has_a_feature_row_or_a_reason_it_has_none():
    covered = {needed[:2] for _pattern, _label, needed in c.FEATURES}
    uncovered = changelog_minors() - covered - set(c.RELEASES_WITHOUT_A_FEATURE)
    assert not uncovered, f"add a FEATURES row (or a reason in RELEASES_WITHOUT_A_FEATURE) for {sorted(uncovered)}"


def test_no_exemption_outlives_the_row_that_replaced_it():
    covered = {needed[:2] for _pattern, _label, needed in c.FEATURES}
    assert not covered & set(c.RELEASES_WITHOUT_A_FEATURE)
    assert set(c.RELEASES_WITHOUT_A_FEATURE) <= changelog_minors()
