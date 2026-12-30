"""A message embed (decision 0030): the real `RequestEmbed` wire shape, with a text fallback for an older server."""

from __future__ import annotations

import datetime
import logging
from typing import Any

MAX_TITLE = 256
MAX_DESCRIPTION = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_FOOTER = 2048
MAX_AUTHOR_NAME = 256
# Title, description, author, footer and every field of an embed together.
MAX_TOTAL = 6000

log = logging.getLogger(__name__)


def _unix_millis(value: int | str | datetime.datetime | None) -> int | None:
    """The server's `timestamp` is integer Unix milliseconds; a datetime (naive means UTC) or ISO 8601 string converts."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"an embed timestamp must be Unix milliseconds, a datetime or an ISO 8601 string, not {value!r}") from None
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return int(value.timestamp() * 1000)
    raise ValueError(f"an embed timestamp must be Unix milliseconds, a datetime or an ISO 8601 string, not {value!r}")


def _length(body: dict[str, Any]) -> int:
    texts = [body.get("title"), body.get("description"), body.get("author", {}).get("name"), body.get("footer", {}).get("text")]
    texts += [text for field in body.get("fields", []) for text in (field["name"], field["value"])]
    return sum(len(text or "") for text in texts)


def _fit(body: dict[str, Any]) -> dict[str, Any]:
    """Drops the last fields, then the end of the description, until the server takes the embed."""
    fields = list(body.get("fields", []))
    while fields and _length({**body, "fields": fields}) > MAX_TOTAL:
        fields.pop()
    dropped = len(body.get("fields", [])) - len(fields)
    if dropped:
        log.warning("an embed was longer than %d characters in all; its last %d fields were left out", MAX_TOTAL, dropped)
        body = {**body, "fields": fields}
    over = _length(body) - MAX_TOTAL
    return {**body, "description": body["description"][:-over]} if over > 0 else body


class Embed:
    """One embed; `to_wire()` is what a bot sends, `render_fallback()` is what an older server sees instead."""

    def __init__(
        self, *, title: str | None = None, description: str | None = None, color: int | None = None,
        footer: str | None = None, url: str | None = None, timestamp: int | str | datetime.datetime | None = None,
    ) -> None:
        self.title = title
        self.description = description
        self.color = color
        self.footer_text = footer
        self.url = url
        self.timestamp = _unix_millis(timestamp)
        self.author: dict[str, str] | None = None
        self.image_url: str | None = None
        self.thumbnail_url: str | None = None
        self.fields: list[dict[str, Any]] = []

    def set_author(self, name: str, *, url: str | None = None) -> Embed:
        self.author = {"name": name[:MAX_AUTHOR_NAME], **({"url": url} if url else {})}
        return self

    def set_footer(self, text: str) -> Embed:
        self.footer_text = text
        return self

    def set_image(self, url: str) -> Embed:
        self.image_url = url
        return self

    def set_thumbnail(self, url: str) -> Embed:
        self.thumbnail_url = url
        return self

    def add_field(self, name: str, value: str, *, inline: bool = False) -> Embed:
        if len(self.fields) >= MAX_FIELDS:
            log.warning("an embed holds %d fields; `%s` was left out", MAX_FIELDS, name)
            return self
        self.fields.append({"name": name[:MAX_FIELD_NAME], "value": value[:MAX_FIELD_VALUE], "inline": inline})
        return self

    def to_wire(self) -> dict[str, Any]:
        """The `RequestEmbed` JSON body decision 0030 defines."""
        body: dict[str, Any] = {}
        if self.title:
            body["title"] = self.title[:MAX_TITLE]
        if self.description:
            body["description"] = self.description[:MAX_DESCRIPTION]
        if self.url:
            body["url"] = self.url
        if self.color is not None:
            body["color"] = self.color
        if self.author:
            body["author"] = self.author
        if self.fields:
            body["fields"] = self.fields
        if self.footer_text:
            body["footer"] = {"text": self.footer_text[:MAX_FOOTER]}
        if self.timestamp is not None:
            body["timestamp"] = self.timestamp
        if self.image_url:
            body["image"] = {"url": self.image_url}
        if self.thumbnail_url:
            body["thumbnail"] = {"url": self.thumbnail_url}
        return _fit(body)

    def render_fallback(self) -> str:
        """A markdown rendering, used as the message's own `content` (never blank) and as the whole reply if the server rejects `embeds`."""
        lines = []
        if self.title:
            title = f"**{self.title}**"
            lines.append(f"[{title}]({self.url})" if self.url else title)
        if self.description:
            lines.append(self.description)
        for field in self.fields:
            lines.append(f"**{field['name']}:** {field['value']}")
        if self.footer_text:
            lines.append(f"_{self.footer_text}_")
        return "\n".join(lines) or "(embed)"
