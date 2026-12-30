"""YouTube addresses: which page names a channel, reading its id off that page, and how a new video reads in chat."""

import asyncio
import re
import urllib.parse

from slimbots.text import escape_mentions
from slimbots.web import JsonService, ServiceError

FEED = "https://www.youtube.com/feeds/videos.xml?channel_id="
HOSTS = ("youtube.com", "m.youtube.com")
USER_AGENT = "Mozilla/5.0 (compatible; slimm-bot-feeds/1.0)"
PAGE_CAP = 4 * 1024 * 1024
TIMEOUT = 20
BARE_ADDRESS = re.compile(r"(?:(?:www|m)\.)?youtube\.com/|youtu\.be/", re.IGNORECASE)
CHANNEL_PATH = re.compile(r"/channel/(UC[\w-]{20,})(?:/[\w-]+)?")
NAMED_PATH = re.compile(r"/(@[^/]+|(?:c|user)/[^/]+)(?:/[\w-]+)?")
PAGE_ID = re.compile(rb'(?:<link rel="canonical" href="https://www\.youtube\.com/channel/|"externalId":")(UC[\w-]{22})"')
BY_ID = "add it by its channel id instead, as youtube.com/channel/UC... (on the channel: Share channel, Copy channel ID)"


def as_url(text):
    """A plain `@name` means YouTube, and a YouTube address may be pasted without its `https://`."""
    text = text.strip()
    if text.startswith("@"):
        return f"https://www.youtube.com/{text}"
    return f"https://{text}" if BARE_ADDRESS.match(text) else text


def channel_page(url):
    """The page to read for a channel named by handle or custom address, or None when the address is something else."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or (parts.hostname or "").removeprefix("www.") not in HOSTS:
        return None
    named = NAMED_PATH.fullmatch(parts.path.rstrip("/"))
    return f"https://www.youtube.com/{named[1]}" if named else None


def is_feed(url):
    parts = urllib.parse.urlsplit(url)
    return (parts.hostname or "").removeprefix("www.") in HOSTS and parts.path == "/feeds/videos.xml"


async def _find_id(chunks):
    """Stops reading as soon as the id shows: a channel page is about 2 MB and names it near the middle."""
    page = bytearray()
    async for chunk in chunks:
        page += chunk
        found = PAGE_ID.search(page)
        if found:
            return found[1].decode("ascii")
        if len(page) > PAGE_CAP:
            break
    return None


async def channel_id(page, *, allow_private=False, transport=None, resolver=None):
    """The `UC...` id a channel page names; a LookupError carries a message that is safe to show.
    A redirect off www.youtube.com, such as to the consent page, is not followed."""
    service = JsonService("YouTube", timeout=TIMEOUT, public_only=True, allow_private=allow_private, transport=transport, resolver=resolver)
    found = None
    try:
        async with asyncio.timeout(TIMEOUT * 2):
            async with service.stream(page, headers={"user-agent": USER_AGENT, "accept-language": "en"}) as answer:
                if answer.status == 404:
                    raise LookupError("YouTube has no channel by that name.")
                if answer.status == 200:
                    found = await _find_id(answer.chunks())
    except (ServiceError, TimeoutError):
        pass
    if found is None:
        raise LookupError(f"could not read the channel id from YouTube's page; {BY_ID}.")
    return found


def video_text(entry, source_name):
    """A new video as a plain message, so the app shows its own playable card; None for an entry that is not a video."""
    if not (entry.key.startswith("yt:video:") and entry.link.startswith("https://www.youtube.com/")):
        return None
    title = entry.title.replace("://", ":/\u200b/")
    return f"new from {escape_mentions(source_name)}: {escape_mentions(title)}\n{entry.link}"
