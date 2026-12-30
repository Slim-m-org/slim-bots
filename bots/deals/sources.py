"""Free-to-keep Steam offers from GamerPower; `get_json` is the one fetch every source in this bot goes through."""

from dataclasses import dataclass
from datetime import datetime, timezone

from slimbots.web import JsonService, ServiceError, ServiceTooLarge

TIMEOUT = 20
MAX_BODY = 2 * 1024 * 1024
USER_AGENT = "slimm-bot-deals/1.0"
GAMERPOWER_URL = "https://www.gamerpower.com/api/giveaways?platform=steam&type=game"
STORE = "steam"
STORE_NAME = "Steam"


class SourceError(Exception):
    """A fetch or parse failure whose message is safe to store and show."""


@dataclass(frozen=True)
class Offer:
    store: str
    offer_id: str
    title: str
    url: str
    ends_at: datetime | None = None
    worth: str = ""
    image: str = ""


async def get_json(transport, url):
    """One GET of a JSON answer; `transport` is None for the network, or the httpx transport a test passes in."""
    service = JsonService(
        "the source", user_agent=USER_AGENT, headers={"accept": "application/json"}, timeout=TIMEOUT, max_bytes=MAX_BODY, transport=transport,
    )
    try:
        response = await service.send("GET", url)
    except ServiceTooLarge:
        raise SourceError("the answer is larger than 2 MB") from None
    except ServiceError as err:
        raise SourceError(str(err)) from err
    if response.status != 200 and not (response.status == 201 and response.body):
        raise SourceError(f"http {response.status}")
    try:
        return response.json()
    except ValueError as err:
        raise SourceError("the answer is not JSON") from err


def parse_time(text):
    """ISO or `YYYY-MM-DD HH:MM:SS` (read as UTC); None for anything else, including GamerPower's `N/A`."""
    if not isinstance(text, str):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _is_offer(item):
    """An active game with what a post needs; any other entry is skipped, so one odd one never stops the rest."""
    if not isinstance(item, dict) or item.get("type") != "Game" or item.get("status") != "Active":
        return False
    return item.get("id") is not None and all(isinstance(item.get(key), str) and item[key] for key in ("title", "open_giveaway_url"))


def parse_gamerpower(data):
    if isinstance(data, dict):
        return []
    if not isinstance(data, list):
        raise SourceError("unexpected GamerPower answer")
    offers = []
    for item in data:
        if not _is_offer(item):
            continue
        offers.append(Offer(
            STORE, str(item["id"]), item["title"], item["open_giveaway_url"], parse_time(item.get("end_date")),
            item.get("worth") if item.get("worth") != "N/A" else "", item.get("image") or "",
        ))
    return offers


async def fetch_offers(transport=None):
    """Returns (offers, error); a failed fetch is a message safe to show, never an exception."""
    try:
        return parse_gamerpower(await get_json(transport, GAMERPOWER_URL)), ""
    except SourceError as err:
        return [], str(err)
