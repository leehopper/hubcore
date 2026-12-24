"""Subject entries shared by model prompts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from string import Formatter
from typing import Any

from hubcore import activity, topics
from hubcore.layout import filing_refusal, identifier_key, subjects
from hubcore.settings import Settings


@dataclass(frozen=True)
class MapEntry:
    text: str
    title: str
    uid: str
    person_keys: tuple[str, ...] | None = None


def map_entries(settings: Settings, scope: str | frozenset[str] | None, *, people_only: bool = False) -> list[MapEntry]:
    hidden = activity.quiet(settings) if scope is not None else frozenset()
    allowed = frozenset({scope}) if isinstance(scope, str) else scope
    opened: dict[str, list[str]] = {}
    if scope is not None and not people_only:
        for topic in topics.open_topics(settings, topics.REUSE):
            opened.setdefault(topic.root, []).append(topic.title)
    entries: list[MapEntry] = []
    for subject in sorted(
        subjects(settings).values(), key=lambda s: (s.type != "root", s.type, s.scope, s.title, s.uid)
    ):
        if subject.status != "active" or subject.uid in hidden or (people_only and subject.type != "person"):
            continue
        if allowed is not None and all(filing_refusal(subject, name) for name in allowed):
            continue
        lines = [f"- {subject.uid} | {subject.type} | {subject.scope} | {subject.title} | {subject.about}"]
        lines.extend(f"    open topic: {title}" for title in sorted(opened.get(subject.uid, [])))
        entries.append(
            MapEntry("\n".join(lines), subject.title, subject.uid, subject.keys if subject.type == "person" else None)
        )
    return entries


def _key(key: str) -> str:
    return identifier_key(f"key:{key}")


def participant_context(entries: list[MapEntry], keys: tuple[str, ...], handles: dict[str, str] | None = None) -> str:
    offered = set(map(_key, keys))
    return ", ".join(
        f"{(handles or {}).get(entry.uid, entry.uid)} ({entry.title})"
        for entry in entries
        if entry.person_keys and not offered.isdisjoint(map(_key, entry.person_keys))
    )


def _shown(entries: list[MapEntry], keys: tuple[str, ...] | None) -> list[MapEntry]:
    if keys is None:
        return entries
    offered = set(map(_key, keys))
    return [entry for entry in entries if not entry.person_keys or not offered.isdisjoint(map(_key, entry.person_keys))]


def render_map(entries: list[MapEntry], keys: tuple[str, ...] | None = None) -> str:
    return "\n".join(entry.text for entry in _shown(entries, keys))


def shows_map(template: str) -> bool:
    """Whether every use of subjects is a bare {subjects}; a spec, conversion or index could cut the map."""
    used = [
        (field, spec, conversion)
        for _, field, spec, conversion in Formatter().parse(template)
        if field is not None and (re.split(r"[.\[]", field, maxsplit=1)[0] == "subjects" or "subjects" in (spec or ""))
    ]
    return bool(used) and all(use == ("subjects", "", None) for use in used)


def handle_map(
    entries: list[MapEntry], keys: tuple[str, ...] | None = None, *, template: str
) -> tuple[str, dict[str, str]]:
    """The map a writer reads, each subject named by a short handle, and each full id's handle.

    A 26-character id is easy for a writer to garble; a handle numbered within this one map is not.
    The map says how to use handles itself, so a custom template that shows it says so too. A
    template that never shows the map gets no handles, so a reply can name subjects only by full id.
    """
    if not shows_map(template):
        return render_map(entries, keys), {}
    shown = _shown(entries, keys)
    handles = {entry.uid: f"M{number}" for number, entry in enumerate(shown, 1)}
    rows = [f"- {handles[entry.uid]}{entry.text.removeprefix(f'- {entry.uid}')}" for entry in shown]
    return "\n".join([HANDLE_NOTE, *rows] if rows else []), handles


HANDLE_NOTE = (
    "Each id below is a short handle that names a subject in this message only. Write a handle only in a field "
    "that asks for a subject id; in statements, topics, titles, descriptions and reasons, name a subject by its title."
)


def resolve(value: Any, handles: dict[str, str]) -> Any:
    """The full id a handle stands for in this one prompt's map; anything else exactly as given."""
    return next((uid for uid, handle in handles.items() if handle == value), value)
