"""bot-seerr's settings, Seerr (Jellyseerr) API client, request-state dedupe and rendering; see docs/framework.md.
Never imports `bot` (the entry point) - see "Splitting a bot across files" there for why."""

import time
import uuid

from arrkit import store
from arrkit.service import AuthError, Service  # noqa: F401 - re-exported for the cog and bot
from slimbots.web import ServiceHTTPError

NAMESPACE = uuid.UUID("73656572-7272-4000-8000-626f74000000")
SERVICE = Service("seerr", "/api/v1")
WATCH_WINDOW = 100
MAX_QUERY_LENGTH = 100
MAX_RESULTS = 8
PENDING_LIMIT = 10
USER_PAGE = 200
USER_SCAN_LIMIT = 5000
REQUEST_SCAN_LIMIT = 10000

PENDING, APPROVED, DECLINED, COMPLETED = 1, 2, 3, 5
MEDIA_PARTIAL, MEDIA_AVAILABLE = 4, 5
# Seerr's permission bits: ADMIN, MANAGE_SETTINGS, MANAGE_USERS, MANAGE_REQUESTS.
PRIVILEGED = 2 | 4 | 8 | 16
UNAVAILABLE_FOR_REQUEST = (2, 3, 5)

SEERR_APPROVER_PERMISSION = "MANAGE_SERVER"
SEERR_DEFAULT_USER_ID = None

LINKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_links (
    slimm_user_id TEXT PRIMARY KEY, seerr_user_id INTEGER NOT NULL, seerr_name TEXT NOT NULL, linked_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ready_messages (
    slimm_user_id TEXT NOT NULL, media TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (slimm_user_id, media, kind)
);
CREATE TABLE IF NOT EXISTS messages_off (slimm_user_id TEXT PRIMARY KEY);
"""


def help_text(prefix):
    return (
        f"commands: `{prefix}request <title>` (pick from buttons), `{prefix}requests` (pending), "
        f"`{prefix}request link`, `{prefix}request unlink`, `{prefix}request notify on|off`, `{prefix}request account`; approvers also `{prefix}request link @member <seerr username>` and `{prefix}request unlink @member`."
    )


def init_db(conn):
    store.init_db(conn, LINKS_SCHEMA)


def configure(bot):
    """Resolves the SEERR_* settings through `bot.setting()`; called once, right after `Bot()` is built."""
    global SEERR_APPROVER_PERMISSION, SEERR_DEFAULT_USER_ID
    SERVICE.configure(bot)
    SEERR_APPROVER_PERMISSION = (bot.setting("SEERR_APPROVER_PERMISSION", "MANAGE_SERVER") or "MANAGE_SERVER").upper()
    SEERR_DEFAULT_USER_ID = bot.setting("SEERR_DEFAULT_USER_ID", None, type=int)


def permission_problem(permissions):
    """The approver permission must name one real slim-m permission bit: NONE would let every member approve."""
    name = SEERR_APPROVER_PERMISSION
    if not name.isupper() or not isinstance(getattr(permissions, name, None), int) or name == "NONE":
        return f"SEERR_APPROVER_PERMISSION {SEERR_APPROVER_PERMISSION!r} is not a slim-m permission name"
    return None


async def api(method, path, params=None, body=None, headers=None):
    return await SERVICE.call(method, path, params, body, headers)


def is_announced(conn, key):
    return store.get_announced(conn, key) is not None


def mark_announced(conn, keys):
    store.mark_announced(conn, [(key, "") for key in keys])


def get_link(conn, slimm_user_id):
    """`(seerr_user_id, seerr_name)` for a member, or None."""
    row = conn.execute("SELECT seerr_user_id, seerr_name FROM user_links WHERE slimm_user_id = ?", (slimm_user_id,)).fetchone()
    return (row[0], row[1]) if row else None


def owner_of(conn, seerr_user_id):
    row = conn.execute("SELECT slimm_user_id FROM user_links WHERE seerr_user_id = ?", (seerr_user_id,)).fetchone()
    return row[0] if row else None


def set_link(conn, slimm_user_id, seerr_user_id, seerr_name):
    conn.execute(
        "INSERT INTO user_links (slimm_user_id, seerr_user_id, seerr_name, linked_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(slimm_user_id) DO UPDATE SET seerr_user_id = excluded.seerr_user_id, "
        "seerr_name = excluded.seerr_name, linked_at = excluded.linked_at",
        (slimm_user_id, seerr_user_id, seerr_name, int(time.time())),
    )
    conn.commit()


def claim_link(conn, slimm_user_id, seerr_user_id, seerr_name):
    """Links unless the Seerr user belongs to someone else; one store call, so two members cannot both take it."""
    if owner_of(conn, seerr_user_id) not in (None, slimm_user_id):
        return False
    set_link(conn, slimm_user_id, seerr_user_id, seerr_name)
    return True


def remove_link(conn, slimm_user_id):
    """True when the member had a link to drop."""
    removed = conn.execute("DELETE FROM user_links WHERE slimm_user_id = ?", (slimm_user_id,)).rowcount
    conn.commit()
    return removed > 0


def user_names(user):
    return {n.lower() for n in (user.get("displayName"), user.get("username"), user.get("jellyfinUsername"), user.get("plexUsername")) if n}


async def all_users():
    """Every Seerr user, a page at a time."""
    users = []
    for skip in range(0, USER_SCAN_LIMIT, USER_PAGE):
        page = (await api("GET", "/user", {"take": USER_PAGE, "skip": skip}) or {}).get("results", [])
        users += page
        if len(page) < USER_PAGE:
            break
    return users


def is_privileged(user):
    """Whether this Seerr user may manage requests or more; one whose permissions Seerr does not state counts as such."""
    permissions = user.get("permissions")
    return not isinstance(permissions, int) or bool(permissions & PRIVILEGED)


async def find_user(name):
    """The Seerr user whose display, jellyfin or plex name is `name` (case-insensitive), else False: None means Seerr did not answer."""
    wanted = name.strip().lower()
    return next((u for u in await all_users() if wanted in user_names(u)), False)


def display_name(user):
    user = user or {}
    return user.get("displayName") or user.get("username") or user.get("jellyfinUsername") or "someone"


async def fetch_recent_requests():
    params = {"take": WATCH_WINDOW, "skip": 0, "filter": "all", "sort": "modified"}
    return (await api("GET", "/request", params) or {}).get("results", [])


async def all_requests():
    """Every request, a page at a time."""
    requests = []
    for skip in range(0, REQUEST_SCAN_LIMIT, WATCH_WINDOW):
        page = (await api("GET", "/request", {"take": WATCH_WINDOW, "skip": skip, "filter": "all"}) or {}).get("results", [])
        requests += page
        if len(page) < WATCH_WINDOW:
            break
    return requests


async def media_details(media_type, tmdb_id):
    """Title, year and tmdb link for a request's media, or a placeholder when Seerr cannot say."""
    try:
        data = await api("GET", f"/{'tv' if media_type == 'tv' else 'movie'}/{tmdb_id}") or {}
    except ServiceHTTPError:
        data = {}
    date = data.get("firstAirDate") or data.get("releaseDate") or ""
    return {"title": data.get("name") or data.get("title") or placeholder_details(tmdb_id)["title"], "year": date[:4]}


def placeholder_details(tmdb_id):
    return {"title": f"tmdb {tmdb_id}", "year": ""}


def bootstrap(conn, requests):
    """A cold start marks every current state announced, so the existing backlog is never posted."""
    if is_announced(conn, "bootstrap|done"):
        return False
    mark_announced(conn, [key for r in requests for _kind, key in request_events(r)] + ["bootstrap|done"])
    return True


def request_events(request):
    """The dedupe keys and kinds this request's current state has earned, in the order they happened."""
    media = request.get("media") or {}
    rid, status = request["id"], request.get("status")
    events = [("requested", f"r|{rid}|new")]
    if status == APPROVED:
        events.append(("approved", f"r|{rid}|approved"))
    elif status == DECLINED:
        events.append(("declined", f"r|{rid}|declined"))
    base = f"m|{media.get('mediaType')}|{media.get('tmdbId')}"
    if media.get("status") == MEDIA_AVAILABLE:
        events.append(("available", f"{base}|available"))
    elif media.get("status") == MEDIA_PARTIAL:
        events.append(("partial", f"{base}|partial"))
    return events


def completed_key(request):
    """The dedupe key of a request whose every part has arrived, else None.
    A title that was already there stays in one state while a new season arrives, so only the request itself tells."""
    return f"r|{request['id']}|completed" if request.get("status") == COMPLETED else None


def is_newly_completed(conn, request):
    key = completed_key(request)
    return key is not None and not is_announced(conn, key)


def fresh_media(conn, requests):
    """The distinct `(media_type, tmdb_id)` pairs whose requests have something unannounced, so they are fetched once."""
    wanted = {}
    for request in requests:
        if is_newly_completed(conn, request) or any(not is_announced(conn, key) for _kind, key in request_events(request)):
            media = request.get("media") or {}
            wanted[(media.get("mediaType"), media.get("tmdbId"))] = None
    return list(wanted)


def plan_posts(conn, requests, details=media_details):
    """Announcements for states not yet announced; a request first seen already approved is one post, not two."""
    posts, availability = [], {}
    for request in sorted(requests, key=lambda r: r["id"]):
        media = request.get("media") or {}
        fresh = [(kind, key) for kind, key in request_events(request) if not is_announced(conn, key)]
        if not fresh:
            continue
        info = details(media.get("mediaType"), media.get("tmdbId"))
        by = display_name(request.get("requestedBy"))
        request_keys = [(kind, key) for kind, key in fresh if kind in ("requested", "approved", "declined")]
        if request_keys:
            kind = request_keys[-1][0]
            posts.append(_post(kind, info, by, request, [k for _, k in request_keys]))
        for kind, key in fresh:
            if kind in ("available", "partial"):
                group = availability.setdefault(key, {"kind": kind, "info": info, "names": [], "request": request})
                group["names"].append(by)
    for key, group in availability.items():
        posts.append(_post(group["kind"], group["info"], ", ".join(sorted(set(group["names"]))), group["request"], [key]))
    return posts


def _post(kind, info, by, request, keys):
    media = request.get("media") or {}
    year = f" ({info['year']})" if info["year"] else ""
    return {
        "kind": kind, "title": f"{info['title']}{year}", "media_type": media.get("mediaType"), "by": by,
        "request_id": request["id"], "keys": keys, "buttons": kind == "requested" and request.get("status") == PENDING,
        "message_id": str(uuid.uuid5(NAMESPACE, "|".join(sorted(keys)) + kind)),
    }


HEADINGS = {"requested": "Requested", "approved": "Approved", "declined": "Declined", "available": "Available", "partial": "Partly available"}


def render_text(post):
    kind = "show" if post["media_type"] == "tv" else "movie"
    return f"{HEADINGS[post['kind']]}: **{post['title']}** [{kind}] - requested by {post['by']}"


async def search(term):
    """Movie and tv matches only (Seerr also returns people), best first."""
    results = (await api("GET", "/search", {"query": term, "page": 1}) or {}).get("results", [])
    return [r for r in results if r.get("mediaType") in ("movie", "tv")][:MAX_RESULTS]


def result_title(item):
    date = item.get("releaseDate") or item.get("firstAirDate") or ""
    year = f" ({date[:4]})" if date[:4] else ""
    kind = "show" if item.get("mediaType") == "tv" else "movie"
    return f"{item.get('title') or item.get('name') or 'Untitled'}{year} [{kind}]"


async def create_request(item, user_id):
    """Files a request for a search result as `user_id`, all seasons for a show.
    The call is made as that user, so Seerr's own rules for them apply."""
    body = {"mediaType": item["mediaType"], "mediaId": item["id"]}
    if item["mediaType"] == "tv":
        body["seasons"] = "all"
    headers = {"x-api-user": str(user_id)} if user_id is not None else None
    return await api("POST", "/request", body=body, headers=headers)


async def set_request_state(request_id, action):
    """`approve` or `decline` a request."""
    return await api("POST", f"/request/{int(request_id)}/{action}")


async def pending_requests():
    params = {"take": PENDING_LIMIT, "skip": 0, "filter": "pending", "sort": "added"}
    data = await api("GET", "/request", params) or {}
    return data.get("results", []), (data.get("pageInfo") or {}).get("results", 0)
