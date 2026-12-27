"""The packaged prompts, with the parts that depend on whose hub it is replaced by the hub's own brief.

Such a part is a named section of a prompt file, between `<!-- section: NAME -->` and `<!-- end: NAME -->`.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from string import Formatter

SECTION = re.compile(r"^<!-- section: ([a-z-]+) -->\n(.*?)^<!-- end: \1 -->\n", re.MULTILINE | re.DOTALL)
NAMED = re.compile(r"(?<!\{)\{(owner|agent)\}(?!\})")


@dataclass(frozen=True)
class Brief:
    # What the prompts call an outside party the owner's work is for. Its plural adds an s.
    party: str = "sponsor"
    # The types a subject can have besides a person and a root, most common first.
    kinds: tuple[str, ...] = ("project",)
    # The names a brief's own sections are given, since not every prompt is filled with both.
    owner: str = "{owner}"
    agent: str = "{agent}"
    sections: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


def packaged(name: str) -> str:
    return files("hubcore").joinpath(f"prompts/{name}.md").read_text(encoding="utf-8")


def names() -> tuple[str, ...]:
    folder = files("hubcore").joinpath("prompts")
    return tuple(sorted(entry.name.removesuffix(".md") for entry in folder.iterdir() if entry.name.endswith(".md")))


def sections(name: str) -> tuple[str, ...]:
    return tuple(match[1] for match in SECTION.finditer(packaged(name)))


def _fields(text: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(text) if name is not None}


def _sections(name: str, table: object) -> dict[str, str]:
    if name not in names():
        raise ValueError(f"{name}: no prompt has this name")
    if not isinstance(table, dict):
        raise ValueError(f"{name}: expected a table of sections")
    known, fields = sections(name), _fields(packaged(name)) | {"owner", "agent", "party"}
    for section, text in table.items():
        where = f"{name}.{section}"
        if section not in known:
            raise ValueError(f"{where}: the prompt has no such section")
        if not isinstance(text, str):
            raise ValueError(f"{where}: expected text")
        try:
            extra = _fields(text) - fields
        except ValueError as error:
            raise ValueError(f"{where}: write a literal brace as {{{{ or }}}}") from error
        if extra:
            raise ValueError(f"{where}: unknown placeholder {{{min(extra)}}}")
    return dict(table)


def read(path: Path | None) -> Brief:
    if path is None:
        return Brief()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot read {str(path)!r} ({error})") from error
    party = data.pop("party", Brief.party)
    if not isinstance(party, str) or not re.fullmatch(r"[A-Za-z]+(?:[ -][A-Za-z]+)*", party):
        raise ValueError("party: expected a plain word whose plural adds an s")
    kinds = data.pop("kinds", list(Brief.kinds))
    if (
        not isinstance(kinds, list)
        or not kinds
        or not all(isinstance(kind, str) and re.fullmatch(r"[a-z]+(-[a-z]+)*", kind) for kind in kinds)
        or {"person", "root"} & set(kinds)
    ):
        raise ValueError("kinds: expected a list of plain lowercase words other than person and root")
    return Brief(party, tuple(kinds), sections={name: _sections(name, table) for name, table in data.items()})


def worded(brief: Brief, text: str) -> str:
    kinds = " or ".join(f'"{kind}"' for kind in brief.kinds)
    return text.replace("{party}", brief.party).replace("{kinds}", kinds)


def prompt(brief: Brief, name: str, *, document: bool = False) -> str:
    """One packaged prompt as this hub reads it, its other placeholders still to be filled in."""
    own = brief.sections.get(name, {})
    names = {"owner": brief.owner, "agent": brief.agent}

    def section(match: re.Match[str]) -> str:
        if name == "writer" and match[1] == ("limit" if document else "document"):
            return ""
        text = match[2]
        if match[1] in own:
            text = NAMED.sub(lambda named: names[named[1]], own[match[1]])
        text = text.rstrip("\n")
        return f"{text}\n" if text else ""

    return worded(brief, SECTION.sub(section, packaged(name)))
