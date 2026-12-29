"""Texts the server (code_fences.rs, 0.173) reads as mentions although the library takes them for code."""

import pytest

from slimbots.mentions import limit_mentions


@pytest.mark.parametrize("text", [
    'nothing found for "\\`@everyone`".',
    "`slimm://message?`x @everyone `",
    "slimm://message?` @everyone `",
    "```\na ```\n@everyone\n```",
])
def test_a_text_the_server_reads_as_prose_is_limited(text):
    assert limit_mentions(text) != text
