"""How `!watch` finds a title, asks what to do about it, and starts the party; see README.md."""

from __future__ import annotations

from functools import partial

from slimbots.limits import ValidationError, require_len
from slimbots.voice import VoiceError, join_to_speak, speak_refusal, start_or_leave

import accounts
import answers
import jellyfin_core
import panel
import picker
import playback_progress
import session_registry
import track_prefs
from stream_session import StreamError, WatchSession

PLAYABLE = ("Movie", "Episode")
_starting: set[str] = set()


async def _refuse_if_busy(ctx, voice_channel_id):
    """One party per call: the bot is one participant there, so a second share would read as the same person's."""
    running = session_registry.session_for_channel(voice_channel_id)
    if running is None and voice_channel_id not in _starting:
        return False
    name = ctx.bot.space.channel_label(voice_channel_id)
    if running is None:
        await answers.tell(ctx, f"a watch party is already starting in {name} - give it a moment.")
        return True
    await answers.tell(ctx, f"already watching **{running.title}** in {name} - `{ctx.bot.prefix}stop` it first. another call can have its own stream.")
    return True


async def _find_item(ctx, query, user_id):
    """The item to play for `query`, searched as `user_id`; None after a reply or once a button chooser has taken over."""
    if not query.strip():
        last = await playback_progress.fetch_last_watched(user_id)
        if last is None:
            await answers.tell(ctx, f"nothing to resume - `{ctx.bot.prefix}watch <title>` to pick something.")
        return last
    try:
        query = require_len(query.strip(), max_len=jellyfin_core.MAX_QUERY_LENGTH, field="a title")
    except ValidationError as err:
        await answers.tell(ctx, str(err))
        return None
    results = await jellyfin_core.watch_search(query, jellyfin_core.MAX_SEARCH_RESULTS, user_id)
    if not results:
        await answers.tell(ctx, f'nothing playable found for "{query}".')
        return None
    if len(results) == 1 and results[0].get("Type") in PLAYABLE:
        return results[0]
    chooser = picker.Pick(
        invoker_id=ctx.author.id, invoker_name=ctx.author.display_name, channel_id=ctx.channel_id,
        on_choose=partial(begin, ctx), items=results[: picker.MAX_MATCHES], query=query,
    )
    await picker.CHOOSER.open(ctx.bot, chooser, reply_to_id=ctx.message.get("id"))
    return None


async def _load_for_playback(ctx, item):
    user_id = await accounts.user_for(ctx.bot, ctx.author.id)
    full_item = await jellyfin_core.fetch_item_for_playback(item["Id"], user_id)
    if full_item is None:
        await answers.tell(ctx, "could not load that title from jellyfin.")
    return full_item


async def begin(ctx, item):
    """Loads the item, and asks resume-or-start-over when the account has a saved position for it."""
    try:
        full_item = await _load_for_playback(ctx, item)
    except jellyfin_core.JellyfinAuthError:
        await answers.tell(ctx, "jellyfin is unavailable right now.")
        return
    if full_item is None:
        return
    duration_seconds = (full_item.get("RunTimeTicks") or 0) / playback_progress.TICKS_PER_SECOND
    saved = playback_progress.saved_position_seconds(full_item, duration_seconds)
    if not saved:
        await launch(ctx, full_item, 0.0)
        return
    question = picker.Pick(
        invoker_id=ctx.author.id, invoker_name=ctx.author.display_name, channel_id=ctx.channel_id,
        on_choose=partial(launch, ctx, full_item), view="resume", resume_seconds=saved,
        title=full_item.get("Name") or "this title",
    )
    await picker.CHOOSER.open(ctx.bot, question, reply_to_id=ctx.message.get("id"))


async def _refuse_a_listener(ctx, voice_channel_id):
    """True, after telling them, when the invoker may not speak in their call themselves."""
    refusal = await speak_refusal(ctx, voice_channel_id, label=ctx.bot.space.channel_label(voice_channel_id))
    if refusal is not None:
        await answers.tell(ctx, refusal)
    return refusal is not None


async def launch(ctx, full_item, start_seconds):
    """Joins the invoker's call as it is now and starts the stream, with the panel as the reply."""
    voice_channel_id = await ctx.bot.voice.find_member(ctx.author.id)
    if voice_channel_id is None:
        await answers.tell(ctx, f"join a voice channel first, then run `{ctx.bot.prefix}watch` again.")
        return
    if await _refuse_a_listener(ctx, voice_channel_id) or await _refuse_if_busy(ctx, voice_channel_id):
        return
    _starting.add(voice_channel_id)
    try:
        await _join_and_start(ctx, full_item, start_seconds, voice_channel_id)
    finally:
        _starting.discard(voice_channel_id)


async def _join_and_start(ctx, full_item, start_seconds, voice_channel_id):
    voice_channel_name = ctx.bot.space.channel_label(voice_channel_id)
    try:
        voice_session = await join_to_speak(ctx.bot.voice, voice_channel_id, label=voice_channel_name, to="stream video/audio")
        audio, captions = track_prefs.usable(full_item, *await track_prefs.load(ctx.bot, ctx.author.id))
        session = WatchSession(
            ctx.bot, ctx.channel_id, voice_channel_id, full_item, ctx.author.id, voice_session, audio_choice=audio, caption_choice=captions,
        )
        await start_or_leave(voice_session, session.start(start_seconds), doing="streaming", expected=(StreamError,))
    except VoiceError as err:
        await answers.tell(ctx, str(err))
        return
    voice_session.on_disconnect(lambda: _stop_if_running(session))
    session.jellyfin_user_id = await accounts.user_for(ctx.bot, ctx.author.id)
    session_registry.add(session)
    session.panel = panel.Panel(ctx.bot, ctx.channel_id)
    await session.panel.post(session, reply_to_id=ctx.message.get("id"))


async def _stop_if_running(session):
    if not session.finished:
        await session.stop(reason="disconnected from the call")


async def run_watch(ctx, query):
    if not ctx.channel_id:
        return
    voice_channel_id = await ctx.bot.voice.find_member(ctx.author.id)
    if voice_channel_id is None:
        await answers.tell(ctx, f"join a voice channel first, then run `{ctx.bot.prefix}watch` again.")
        return
    if await _refuse_a_listener(ctx, voice_channel_id) or await _refuse_if_busy(ctx, voice_channel_id):
        return
    try:
        user_id = await accounts.user_for(ctx.bot, ctx.author.id)
        if user_id is None:
            p = ctx.bot.prefix
            await answers.tell(ctx, f"`{p}watch` needs your own jellyfin account here - `{p}jellyfin link` links it.")
            return
        item = await _find_item(ctx, query, user_id)
    except jellyfin_core.JellyfinAuthError:
        await answers.tell(ctx, "jellyfin is unavailable right now.")
        return
    if item is not None:
        await begin(ctx, item)
