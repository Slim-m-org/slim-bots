"""Matching listed words the way a reader reads them; see README.md."""

import re
import unicodedata

from link_rules import visible_text

# Formatting marks put inside a word draw nothing, so the word is also read without them.
_FORMATTING = re.compile(r"[*_~|`]")
# Combining marks belong to their letter, and an emoji is a word of its own.
_KEPT_CATEGORIES = frozenset({"Mn", "Mc", "So"})


def words_of(text):
    """`text` as lowercase words between single spaces; punctuation and formatting separate them."""
    lowered = text.lower().replace("\u2019", "'")
    kept = "".join(c if c.isalnum() or c == "'" or unicodedata.category(c) in _KEPT_CATEGORIES else " " for c in lowered)
    return f" {' '.join(word.strip(chr(39)) for word in kept.split())} "


def find_word(text, listed):
    """The first listed word or phrase that stands in `text` as whole words, or None."""
    # Line breaks and tabs are control characters too, but they separate words.
    seen = "".join(c if c.isspace() else visible_text(c) for c in text)
    readings = (words_of(seen), words_of(_FORMATTING.sub("", seen)))
    return next((word for word in listed if words_of(word).strip() and any(words_of(word) in r for r in readings)), None)
