"""Finding links the way a reader sees them; see README.md."""

import re

from slimbots.hidden_chars import is_hidden_char


def strip_punctuation(token):
    return token.strip("<>()[]{}\"'.,;:!?")


# Where the client starts a link: any "http(s)://" not glued to a word character, up to the next space; a hidden character is not a word character.
_LINK_START = re.compile(r"(?<![A-Za-z0-9_])(?:https?://|www\.)[^\s]+", re.IGNORECASE)


def visible_text(text):
    """`text` without the characters a reader never sees, so one cannot split a link."""
    return "".join(char for char in text if not is_hidden_char(char))


def host_of(address):
    """The host an address or a domain names, lowercased, without a leading `www.`, a port or a trailing dot."""
    rest = visible_text(address).split("://", 1)[-1]
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0].lower()
    host = strip_punctuation(host.strip())
    return host.removeprefix("www.")


def link_domains(text):
    """Host of every http(s):// or www. link in `text`."""
    return [host for match in _LINK_START.finditer(text) if (host := host_of(match.group()))]
