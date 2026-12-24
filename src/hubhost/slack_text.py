"""Text primitives shared with meeting write-time sanitization."""

from __future__ import annotations

import re

INVISIBLE_RE = re.compile("[\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")

BARE_URL_RE = re.compile(r"://")


def sanitize(text: object) -> str:
    return " ".join(str(text).split())


def neutralise_brackets(text: str) -> str:
    return text.replace("[", "(").replace("]", ")")


def unescape_entities(text: str) -> str:
    """Decode the 3 HTML entities Slack delivers in message text (& < >) so the gate
    works on plain text — mirrors format_message's own pre-escape decode (slack.py
    pass 6). Without it the leading-clause splitter would cut inside an entity's ';'
    (e.g. '&amp; ' → break) and link_text would double-encode a pre-escaped '&amp;'
    into '&amp;amp;'. '&' first so a later '<'/'>' decode can't re-introduce one."""
    return text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


def scrub_field(text: object, cap: int = 200) -> str:
    """Neutralize untrusted delivery fields before adding trusted links or markup."""
    value = sanitize(text)
    value = "".join(char for char in value if ord(char) >= 0x20 and ord(char) != 0x7F)
    value = INVISIBLE_RE.sub("", value)
    value = " ".join(token for token in value.split(" ") if not BARE_URL_RE.search(token))
    value = neutralise_brackets(value)
    for before, after in (("<", "("), (">", ")"), ("`", "'")):
        value = value.replace(before, after)
    return value[:cap]
