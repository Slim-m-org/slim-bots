"""bot-jellyfin's settings, Jellyfin API client, and post grouping/rendering; see docs/framework.md.
Never imports `bot` (the entry point) - see "Splitting a bot across files" there for why."""

import logging
import time
import urllib.parse
import uuid

from slimbots import KeyValueTable, LedgerTable, style
from slimbots import jellyfin as jellyfin_api
from slimbots.jellyfin import JellyfinAuthError
from slimbots.web import ServiceError
from slimbots.limits import Cooldown
from slimbots.migrations import ensure_columns

import languages
import track_prefs
import tracks

log = logging.getLogger("jellyfin")

MAX_ITEMS_PER_POLL = 500
MIN_POLL_SECONDS = 15
PAGE_SIZE = 200
OVERVIEW_MAX_CHARS = 220
# Named so a CDN in front of either server can tell this apart from a browser.
USER_AGENT = "slimm-bot-jellyfin/1.0"
NAMESPACE = uuid.UUID("6e6f6220-6a65-6c6c-7966-696e2d626f74")

FIELDS = "Overview,DateCreated,Genres,SeriesId,SeriesName,SeasonName,ParentIndexNumber,IndexNumber,AlbumId,Album,AlbumArtist,ProviderIds,ProductionYear"

COMMAND_COOLDOWN_SECONDS = 20
MAX_SEARCH_RESULTS = 8
MAX_QUERY_LENGTH = 100
RECENT_DEFAULT_DAYS = 7
RECENT_MAX_DAYS = 30

HELP_TEXT = (
    "commands: `!jellyfin search <query>`, "
    f"`!jellyfin recent [days]` (default {RECENT_DEFAULT_DAYS}, max {RECENT_MAX_DAYS}), "
    "`!jellyfin link` (then `!jellyfin link confirm`), `!jellyfin unlink`, `!jellyfin account`."
)

# What `!watch`/`!subs` need beyond FIELDS: total runtime, and the audio/subtitle track list.
STREAM_FIELDS = "RunTimeTicks,MediaStreams"
# Jellyfin downmixes to stereo itself; left to the source it encoded 5.1 at 640 kbps for the bot to throw away, at 0.75 of a core.
STREAM_AUDIO_CHANNELS = 2
STREAM_AUDIO_BITRATE = 256_000

# An httpx transport, for tests to answer in place of the network.
TRANSPORT = None
# Names this bot's transcodes to Jellyfin, which ends one early only when told both its device and its play session.
STREAM_DEVICE_ID = "slim-bots-jellyfin"
# Populated once by configure(); a bot script calls it right after building Bot().
JELLYFIN_URL = ""
JELLYFIN_ALLOW_HTTP = False
JELLYFIN_API_KEY = ""
JELLYFIN_ITEM_TYPES = []
JELLYFIN_LIBRARY_IDS = []
JELLYFIN_POLL_SECONDS = 300
JELLYFIN_BATCH_THRESHOLD = 3
JELLYFIN_LIBRARY_ROUTES = {}
JELLYFIN_EXCLUDE_GENRES = set()
JELLYFIN_STREAM_WIDTH = 1280
JELLYFIN_STREAM_HEIGHT = 720
JELLYFIN_STREAM_FPS = 30
JELLYFIN_STREAM_MAX_BITRATE = 8_000_000
# Reused as the WebRTC ceiling too by default - the transcode's own bitrate, not a guess; see README.md.
JELLYFIN_STREAM_WEBRTC_MAX_BITRATE = None
JELLYFIN_STREAM_AUDIO_MAX_BITRATE = 128_000
JELLYFIN_STREAM_VIDEO_CODEC = None
JELLYFIN_STREAM_VIDEO_ENCODER = None
JELLYFIN_AUTOPLAY_NEXT = False
# The language key members read captions in; None never turns captions on by itself.
SUBTITLE_LANGUAGE = None
# Where a viewer's own client reaches jellyfin; empty means direct play is not offered.
JELLYFIN_DIRECT_URL = ""
JELLYFIN_NEXT_WAIT_SECONDS = 180
JELLYFIN_DEDUPE_DAYS = 7
JELLYFIN_REANNOUNCE_REPLACED = False

_command_cooldown = Cooldown(COMMAND_COOLDOWN_SECONDS)


def parse_library_routes(spec):
    """`"libraryId:channelId,..."` -> `{library_id: channel_id}`; a library not listed posts to `bot.channel`."""
    routes = {}
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair:
            continue
        library_id, _, channel_id = pair.partition(":")
        if not library_id or not channel_id:
            raise RuntimeError(f"bad JELLYFIN_LIBRARY_ROUTES entry: {pair!r}")
        routes[library_id.strip()] = channel_id.strip()
    return routes


VIDEO_CODECS = ("vp8", "h264")
VIDEO_ENCODERS = ("software", "hardware", "nvenc", "vaapi")


def parse_choice(value, choices, name):
    """An empty setting is None (livekit's own default); anything else must be one of `choices`, case-insensitively."""
    value = str(value or "").strip().lower()
    if value and value not in choices:
        raise RuntimeError(f"{name} must be one of {', '.join(choices)}, not {value!r}")
    return value or None


def parse_language(value, name):
    """A language code or name as its key, or None for `off` or empty; anything else unknown is a setting error."""
    value = str(value or "").strip()
    if not value or value.lower() == tracks.OFF:
        return None
    key = languages.language_key(value)
    if key is None:
        raise RuntimeError(f"{name} must be a language such as en, eng or English, or off, not {value!r}")
    return key


def configure(bot):
    """Resolves every JELLYFIN_* setting through `bot.setting()`; called once, right after `Bot()` is built."""
    global JELLYFIN_URL, JELLYFIN_API_KEY, JELLYFIN_ALLOW_HTTP, JELLYFIN_ITEM_TYPES, JELLYFIN_LIBRARY_IDS
    global JELLYFIN_POLL_SECONDS, JELLYFIN_BATCH_THRESHOLD, JELLYFIN_LIBRARY_ROUTES, JELLYFIN_EXCLUDE_GENRES
    global JELLYFIN_STREAM_WIDTH, JELLYFIN_STREAM_HEIGHT, JELLYFIN_STREAM_FPS, JELLYFIN_STREAM_MAX_BITRATE
    global JELLYFIN_STREAM_WEBRTC_MAX_BITRATE, JELLYFIN_STREAM_AUDIO_MAX_BITRATE
    global JELLYFIN_STREAM_VIDEO_CODEC, JELLYFIN_STREAM_VIDEO_ENCODER
    global JELLYFIN_AUTOPLAY_NEXT, JELLYFIN_NEXT_WAIT_SECONDS, JELLYFIN_DIRECT_URL
    global JELLYFIN_DEDUPE_DAYS, JELLYFIN_REANNOUNCE_REPLACED, SUBTITLE_LANGUAGE
    JELLYFIN_URL = (bot.setting("JELLYFIN_URL", required=True) or "").rstrip("/")
    JELLYFIN_API_KEY = bot.setting("JELLYFIN_API_KEY", required=True) or ""
    JELLYFIN_ALLOW_HTTP = bot.setting("JELLYFIN_ALLOW_HTTP", False, type=bool)
    JELLYFIN_ITEM_TYPES = bot.setting("JELLYFIN_ITEM_TYPES", ["Movie", "Episode"], type=list)
    JELLYFIN_LIBRARY_IDS = bot.setting("JELLYFIN_LIBRARY_IDS", [], type=list)
    JELLYFIN_POLL_SECONDS = bot.setting("JELLYFIN_POLL_SECONDS", 300, type=int, minimum=MIN_POLL_SECONDS)
    JELLYFIN_BATCH_THRESHOLD = bot.setting("JELLYFIN_BATCH_THRESHOLD", 3, type=int)
    JELLYFIN_LIBRARY_ROUTES = parse_library_routes(bot.setting("JELLYFIN_LIBRARY_ROUTES", "") or "")
    JELLYFIN_EXCLUDE_GENRES = {g.lower() for g in bot.setting("JELLYFIN_EXCLUDE_GENRES", [], type=list)}
    JELLYFIN_STREAM_WIDTH = bot.setting("JELLYFIN_STREAM_WIDTH", 1280, type=int)
    JELLYFIN_STREAM_HEIGHT = bot.setting("JELLYFIN_STREAM_HEIGHT", 720, type=int)
    JELLYFIN_STREAM_FPS = bot.setting("JELLYFIN_STREAM_FPS", 30, type=int)
    JELLYFIN_STREAM_MAX_BITRATE = bot.setting("JELLYFIN_STREAM_MAX_BITRATE", 8_000_000, type=int)
    JELLYFIN_STREAM_WEBRTC_MAX_BITRATE = bot.setting("JELLYFIN_STREAM_WEBRTC_MAX_BITRATE", None, type=int) or JELLYFIN_STREAM_MAX_BITRATE
    JELLYFIN_STREAM_AUDIO_MAX_BITRATE = bot.setting("JELLYFIN_STREAM_AUDIO_MAX_BITRATE", 128_000, type=int)
    JELLYFIN_STREAM_VIDEO_CODEC = parse_choice(bot.setting("JELLYFIN_STREAM_VIDEO_CODEC", ""), VIDEO_CODECS, "JELLYFIN_STREAM_VIDEO_CODEC")
    JELLYFIN_STREAM_VIDEO_ENCODER = parse_choice(
        bot.setting("JELLYFIN_STREAM_VIDEO_ENCODER", ""), VIDEO_ENCODERS, "JELLYFIN_STREAM_VIDEO_ENCODER",
    )
    JELLYFIN_AUTOPLAY_NEXT = bot.setting("JELLYFIN_AUTOPLAY_NEXT", False, type=bool)
    JELLYFIN_NEXT_WAIT_SECONDS = bot.setting("JELLYFIN_NEXT_WAIT_SECONDS", 180, type=int)
    JELLYFIN_DIRECT_URL = (bot.setting("JELLYFIN_DIRECT_URL", "") or "").rstrip("/")
    SUBTITLE_LANGUAGE = parse_language(bot.setting("JELLYFIN_SUBTITLE_LANGUAGE", "en"), "JELLYFIN_SUBTITLE_LANGUAGE")
    JELLYFIN_DEDUPE_DAYS = bot.setting("JELLYFIN_DEDUPE_DAYS", 7, type=int)
    JELLYFIN_REANNOUNCE_REPLACED = bot.setting("JELLYFIN_REANNOUNCE_REPLACED", False, type=bool)


def check_jellyfin_config():
    """A plaintext JELLYFIN_URL leaks the API key outside your own network; presence is `bot.setting`'s job, not this one's."""
    return jellyfin_api.url_problem(JELLYFIN_URL, allow_http=JELLYFIN_ALLOW_HTTP)


def channel_problem(bot):
    """More than one channel names no default, which only works when every library read has a channel of its own."""
    every_library_routed = JELLYFIN_LIBRARY_IDS and all(JELLYFIN_LIBRARY_ROUTES.get(i) for i in JELLYFIN_LIBRARY_IDS)
    if not bot.channels or bot.channel or every_library_routed:
        return None
    return f"SLIMM_CHANNELS must be the one channel new items go to, and it names {len(bot.channels)} (or list every library in JELLYFIN_LIBRARY_IDS and in JELLYFIN_LIBRARY_ROUTES)"


def target_channel(bot, library_id):
    return JELLYFIN_LIBRARY_ROUTES.get(library_id) or bot.channel


def is_excluded(item):
    if not JELLYFIN_EXCLUDE_GENRES:
        return False
    genres = {g.lower() for g in (item.get("Genres") or [])}
    return bool(genres & JELLYFIN_EXCLUDE_GENRES)


def jellyfin_auth_header():
    return jellyfin_api.auth_header(JELLYFIN_API_KEY)


def service():
    """The Jellyfin `JsonService` for the configured url and key; built per call so a test can repoint it."""
    return jellyfin_api.service(JELLYFIN_URL, JELLYFIN_API_KEY, user_agent=USER_AGENT, transport=TRANSPORT)


async def jf_get(path, params=None):
    """One authenticated Jellyfin GET, returning parsed JSON; a rejected key raises `JellyfinAuthError`."""
    return await service().get(path, params)


async def jf_get_bytes(path):
    """One authenticated Jellyfin GET for raw bytes, or None - a missing poster never blocks its message."""
    try:
        return await service().get_bytes(path)
    except ServiceError as err:
        log.warning("jellyfin GET %s failed: %s: %s", path.split("?")[0], type(err).__name__, err)
        return None


STATE = KeyValueTable("state")
POSTED_ITEMS = LedgerTable("posted_items", key="item_id", detail=None, at="posted_at")


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS posted_media (media_key TEXT PRIMARY KEY, posted_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS user_links (
            slimm_user_id TEXT PRIMARY KEY, jellyfin_user_id TEXT NOT NULL, jellyfin_name TEXT NOT NULL, linked_at INTEGER NOT NULL
        );
        """
    )
    STATE.create(conn)
    POSTED_ITEMS.create(conn)
    track_prefs.init(conn)
    ensure_columns(conn, "user_links", {"verified": "INTEGER NOT NULL DEFAULT 0"})
    # Before the unique index, a jellyfin user claimed twice keeps only its oldest claim.
    conn.execute(
        "DELETE FROM user_links WHERE EXISTS (SELECT 1 FROM user_links AS older WHERE older.jellyfin_user_id = user_links.jellyfin_user_id "
        "AND (older.linked_at < user_links.linked_at OR (older.linked_at = user_links.linked_at AND older.rowid < user_links.rowid)))"
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS user_links_jellyfin_user ON user_links (jellyfin_user_id)")
    conn.commit()


def get_cursor(conn):
    return STATE.get(conn, "cursor")


def advance_cursor(conn, value):
    """Only ever moves forward; a lexicographic compare on a fixed-width ISO 8601 UTC string sorts chronologically too."""
    STATE.advance(conn, "cursor", value)
    conn.commit()


def cursor_below_unsent(target, unsent_items):
    """`target`, held back to the oldest unsent item: the next poll reads from the cursor, so passing one would drop it."""
    return min([target, *(item["DateCreated"] for item in unsent_items)])


def already_posted(conn, item_id):
    return POSTED_ITEMS.has(conn, item_id)


def media_keys(item):
    """Identity that survives a file swap: episodes by series/season/episode, movies by provider ids else name and year."""
    if item.get("Type") == "Episode":
        season = item.get("ParentIndexNumber", item.get("SeasonName"))
        if not item.get("SeriesId") or season is None or item.get("IndexNumber") is None:
            return []
        return [f"episode:{item['SeriesId']}:{season}:{item['IndexNumber']}"]
    if item.get("Type") == "Movie":
        providers = {k.lower(): str(v) for k, v in (item.get("ProviderIds") or {}).items() if v and k.lower() in ("tmdb", "imdb")}
        if providers:
            return [f"movie:{k}:{v}" for k, v in sorted(providers.items())]
        if item.get("Name") and item.get("ProductionYear"):
            return [f"movie:name:{item['Name'].strip().lower()}:{item['ProductionYear']}"]
    return []


def announced_recently(conn, item):
    """True when an item of the same media went out within JELLYFIN_DEDUPE_DAYS; 0 days turns the check off."""
    if JELLYFIN_DEDUPE_DAYS <= 0:
        return False
    since = int(time.time()) - JELLYFIN_DEDUPE_DAYS * 86400
    return any(
        conn.execute("SELECT 1 FROM posted_media WHERE media_key = ? AND posted_at > ?", (key, since)).fetchone()
        for key in media_keys(item)
    )


def mark_posted(conn, item_ids, quiet=False, items=()):
    """`items` also stamps their media keys, which is what lets a replaced file be recognised later."""
    now = int(time.time())
    POSTED_ITEMS.add_many(conn, item_ids, at=0 if quiet else now)
    conn.executemany(
        "INSERT INTO posted_media (media_key, posted_at) VALUES (?, ?) "
        "ON CONFLICT(media_key) DO UPDATE SET posted_at = excluded.posted_at",
        [(key, now) for item in items for key in media_keys(item)],
    )
    conn.commit()


async def bootstrap_plan():
    """The network half of a cold start: `(newest_at, ids at that instant)`, or None for an empty library."""
    newest = await newest_item()
    if newest is None:
        return None
    newest_at = newest["DateCreated"]
    return newest_at, [item["Id"] for item in await items_since(newest_at)]


def apply_bootstrap(conn, plan):
    """A cold start: mark everything at the newest instant already-posted and start watching from there; see README.md."""
    if get_cursor(conn) is not None:
        return
    if plan is None:
        advance_cursor(conn, "0001-01-01T00:00:00.0000000Z")
        return
    newest_at, boundary_ids = plan
    mark_posted(conn, boundary_ids, quiet=True)
    advance_cursor(conn, newest_at)


async def fetch_page(library_id, start_index, limit):
    """One `/Items` page, newest `DateCreated` first."""
    params = {
        "recursive": "true", "sortBy": "DateCreated", "sortOrder": "Descending", "fields": FIELDS,
        "includeItemTypes": ",".join(JELLYFIN_ITEM_TYPES) if JELLYFIN_ITEM_TYPES else None,
        "startIndex": start_index, "limit": limit,
    }
    if library_id:
        params["parentId"] = library_id
    params = {k: v for k, v in params.items() if v is not None}
    return (await jf_get("/Items", params)).get("Items", [])


async def newest_item():
    """The single newest item across every configured library, or None for an empty one."""
    newest = None
    for library_id in JELLYFIN_LIBRARY_IDS or [None]:
        page = await fetch_page(library_id, 0, 1)
        if page and (newest is None or page[0]["DateCreated"] > newest["DateCreated"]):
            newest = page[0]
    return newest


async def _items_since_in_library(library_id, cursor):
    """One library's page-by-page walk backward until an item's `DateCreated` falls below `cursor`; see README.md."""
    collected = {}
    start_index = 0
    while len(collected) < MAX_ITEMS_PER_POLL:
        page = await fetch_page(library_id, start_index, PAGE_SIZE)
        if not page:
            return collected
        crossed_cursor = False
        for item in page:
            if item["DateCreated"] < cursor:
                crossed_cursor = True
                break
            item["_library_id"] = library_id
            collected[item["Id"]] = item
        if crossed_cursor or len(page) < PAGE_SIZE:
            return collected
        start_index += PAGE_SIZE
    return collected


async def items_since(cursor):
    """Pages backward from the newest item in each configured library until `DateCreated` falls below `cursor`."""
    by_id = {}
    for library_id in JELLYFIN_LIBRARY_IDS or [None]:
        by_id.update(await _items_since_in_library(library_id, cursor))
    return sorted(by_id.values(), key=lambda item: item["DateCreated"])


def unseen_items(conn, fetched):
    """`fetched` minus what was posted, minus replacements of media already announced; those are recorded so the window ending cannot resurrect them."""
    fresh = [item for item in fetched if not already_posted(conn, item["Id"])]
    if JELLYFIN_REANNOUNCE_REPLACED:
        return fresh
    kept, seen = [], set()
    for item in fresh:
        keys = media_keys(item)
        if announced_recently(conn, item) or seen.intersection(keys):
            mark_posted(conn, [item["Id"]], quiet=True)
            continue
        seen.update(keys)
        kept.append(item)
    return kept


def group_key(item):
    kind = item.get("Type")
    if kind == "Episode" and item.get("SeriesId"):
        return ("series", item["SeriesId"])
    if kind == "Audio" and item.get("AlbumId"):
        return ("album", item["AlbumId"])
    return ("single", item["Id"])


def build_posts(items):
    """Groups new items into this poll cycle's messages, in first-seen order; see README.md's batching rule."""
    groups, order = {}, []
    for item in items:
        key = group_key(item)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(item)

    posts = []
    singles_by_type = {}
    for key in order:
        kind = key[0]
        group = groups[key]
        if kind == "series":
            posts.append(render_series_post(group))
        elif kind == "album":
            posts.append(render_album_post(group))
        else:
            singles_by_type.setdefault(group[0]["Type"], []).append(group[0])

    for item_type, group in singles_by_type.items():
        if len(group) > JELLYFIN_BATCH_THRESHOLD:
            posts.append(render_collapsed_post(item_type, group))
        else:
            posts.extend(render_single_post(item) for item in group)
    return posts


def trimmed_overview(item):
    overview = (item.get("Overview") or "").strip()
    if len(overview) <= OVERVIEW_MAX_CHARS:
        return overview
    return overview[:OVERVIEW_MAX_CHARS].rsplit(" ", 1)[0] + "..."


def render_single_post(item):
    item_type = item.get("Type")
    year = item.get("ProductionYear")
    title = f"{item_type} added: {item['Name']}" + (f" ({year})" if year else "")
    return make_card(title, trimmed_overview(item), [item["Id"]], item["DateCreated"], item["Id"], item.get("_library_id"))


def render_series_post(episodes):
    series_name = episodes[0].get("SeriesName") or "Unknown series"
    if len(episodes) == 1:
        return render_episode_post(episodes[0], series_name)

    by_season, season_order = {}, []
    for episode in episodes:
        season = episode.get("SeasonName") or "Unknown season"
        if season not in by_season:
            by_season[season] = []
            season_order.append(season)
        by_season[season].append(episode)

    lines = []
    for season in season_order:
        eps = sorted(e.get("IndexNumber") or 0 for e in by_season[season])
        span = f"episode {eps[0]}" if len(eps) == 1 else f"episodes {eps[0]}-{eps[-1]}"
        lines.append(f"{season}: {len(by_season[season])} ({span})")
    max_created = max(e["DateCreated"] for e in episodes)
    return make_card(
        f"{series_name}: {len(episodes)} new episodes", "\n".join(lines), [e["Id"] for e in episodes],
        max_created, episodes[0]["SeriesId"], episodes[0].get("_library_id"),
    )


def render_episode_post(episode, series_name):
    season = episode.get("SeasonName") or ""
    number = episode.get("IndexNumber")
    tag = f"{season} episode {number}" if number is not None else season
    title = episode.get("Name") or ""
    label = f"New episode: {series_name} - {tag}" + (f' "{title}"' if title else "")
    return make_card(label, None, [episode["Id"]], episode["DateCreated"], episode.get("SeriesId"), episode.get("_library_id"))


def render_album_post(tracks):
    artist = tracks[0].get("AlbumArtist") or "Unknown artist"
    album = tracks[0].get("Album") or "Unknown album"
    if len(tracks) == 1:
        title = f"Track added: {artist} - {tracks[0]['Name']} ({album})"
    else:
        title = f"Album added: {artist} - {album} ({len(tracks)} tracks)"
    max_created = max(t["DateCreated"] for t in tracks)
    return make_card(title, None, [t["Id"] for t in tracks], max_created, tracks[0]["AlbumId"], tracks[0].get("_library_id"))


def render_collapsed_post(item_type, items):
    plural = f"{item_type}s" if not item_type.endswith("s") else item_type
    names = [item["Name"] for item in items[:3]]
    rest = len(items) - len(names)
    named = ", ".join(names) + (f" and {rest} more" if rest > 0 else "")
    max_created = max(item["DateCreated"] for item in items)
    return make_card(f"{len(items)} {plural} added: {named}", None, [item["Id"] for item in items], max_created, None, items[0].get("_library_id"))


def make_card(title, description, item_ids, max_created, poster_item_id, library_id):
    """A plain dict: what `send_post` needs to post and track one message; see README.md's embed seam."""
    return {
        "title": title, "description": description, "item_ids": item_ids, "max_created": max_created,
        "poster_item_id": poster_item_id, "library_id": library_id,
        "message_id": str(uuid.uuid5(NAMESPACE, ",".join(sorted(item_ids)))),
    }


def render_text(card):
    return f"{card['title']}\n{card['description']}" if card.get("description") else card["title"]


def render_embed(card):
    """`render_text`'s seam as a real `Embed`; the poster stays a separate attachment - see docs/framework.md."""
    return style.info(card["title"], card.get("description"))


async def _scoped_search(params, limit, user_id):
    """`/Items` matches inside JELLYFIN_LIBRARY_IDS, as `user_id` may see them, minus excluded genres, as the poll loop scopes."""
    if user_id:
        params["userId"] = user_id
    found = {}
    for library_id in JELLYFIN_LIBRARY_IDS or [None]:
        library_params = {**params, "parentId": library_id} if library_id else params
        for item in (await jf_get("/Items", library_params)).get("Items", []):
            if not is_excluded(item):
                found.setdefault(item["Id"], item)
    return list(found.values())[:limit]


async def search_items(query, limit, user_id=None):
    params = {
        "searchTerm": query, "recursive": "true", "fields": FIELDS,
        "includeItemTypes": ",".join(JELLYFIN_ITEM_TYPES) if JELLYFIN_ITEM_TYPES else None, "limit": limit,
    }
    return await _scoped_search({k: v for k, v in params.items() if v is not None}, limit, user_id)


async def watch_search(query, limit, user_id=None):
    """Matches `!watch` can start or drill into: movies and episodes to play, series to browse."""
    params = {"searchTerm": query, "recursive": "true", "fields": FIELDS, "includeItemTypes": "Movie,Series,Episode", "limit": limit}
    return await _scoped_search(params, limit, user_id)


async def series_seasons(series_id, user_id=None):
    params = {"userId": user_id} if user_id else {}
    return (await jf_get(f"/Shows/{series_id}/Seasons", params)).get("Items", [])


async def season_episodes(series_id, season_id, user_id=None):
    params = {"seasonId": season_id, "fields": STREAM_FIELDS}
    if user_id:
        params["userId"] = user_id
    return (await jf_get(f"/Shows/{series_id}/Episodes", params)).get("Items", [])


async def fetch_item_for_playback(item_id, user_id=None):
    """One item's `RunTimeTicks`, `MediaStreams` (audio/subtitle track list) and, given a `user_id`, that user's `UserData` - what `!watch`/`!subs` need."""
    params = {"ids": item_id, "fields": STREAM_FIELDS}
    if user_id:
        params["userId"] = user_id
    items = (await jf_get("/Items", params)).get("Items", [])
    return items[0] if items else None


async def next_episode(item, user_id=None):
    """The episode after `item` in its series, with playback fields, or None for a movie or a finale."""
    series_id = item.get("SeriesId")
    if item.get("Type") != "Episode" or not series_id:
        return None
    params = {"startItemId": item["Id"], "limit": 2, "fields": STREAM_FIELDS}
    if user_id:
        params["userId"] = user_id
    episodes = (await jf_get(f"/Shows/{series_id}/Episodes", params)).get("Items", [])
    later = [e for e in episodes if e.get("Id") != item["Id"]]
    return later[0] if later else None


def subtitle_streams(item):
    return tracks.streams(item, "Subtitle")


def find_subtitle_stream(item, language):
    """The subtitle track a typed language names, by code or name; see tracks.find_subtitle."""
    return tracks.find_subtitle(item, language)


def build_subtitle_url(item_id, stream):
    """Asking for a subtitle track makes Jellyfin read every embedded one out of the file, into the cache a burn-in uses."""
    kind = "ass" if (stream.get("Codec") or "").lower() in ("ass", "ssa") else "srt"
    return f"{JELLYFIN_URL}/Videos/{item_id}/{item_id}/Subtitles/{int(stream['Index'])}/Stream.{kind}"


def build_stream_url(
    item_id, *, start_seconds=0.0, audio_stream_index=None, subtitle_stream_index=None, max_width=None, video_bitrate=None,
    play_session_id=None,
):
    """A progressive H.264/AAC transcode URL, seekable via `StartTimeTicks`; see README.md's watch-party section.
    `Container=mkv`, not `ts` - a live Jellyfin 12.1 server's `ts` progressive mux silently drops the audio stream."""
    # Jellyfin keys a transcode by item, device and PlaySessionId, so a restart without a fresh one replays the old stream.
    params = {
        "Static": "false", "VideoCodec": "h264", "AudioCodec": "aac", "Container": "mkv",
        "AudioChannels": STREAM_AUDIO_CHANNELS, "AudioBitrate": STREAM_AUDIO_BITRATE,
        "MaxWidth": max_width or JELLYFIN_STREAM_WIDTH, "VideoBitrate": video_bitrate or JELLYFIN_STREAM_MAX_BITRATE,
        "StartTimeTicks": int(start_seconds * 10_000_000),
        # A title under VideoBitrate would be copied from the keyframe before the seek, seconds ahead of its own sound.
        "AllowVideoStreamCopy": "false",
    }
    if play_session_id is not None:
        params["PlaySessionId"] = play_session_id
        params["DeviceId"] = STREAM_DEVICE_ID
    if audio_stream_index is not None:
        params["AudioStreamIndex"] = audio_stream_index
    if subtitle_stream_index is not None:
        params["SubtitleStreamIndex"] = subtitle_stream_index
        params["SubtitleMethod"] = "Encode"
        # Without this Jellyfin 12 stamps the sound from zero and the picture from the seek, 41 minutes apart on a 41 minute seek.
        params["CopyTimestamps"] = "true"
    query = urllib.parse.urlencode(params)
    return f"{JELLYFIN_URL}/Videos/{item_id}/stream?{query}"
