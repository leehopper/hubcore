"""Read filed conversation days in stretches and publish lasting facts."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict, deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime
from itertools import groupby, islice
from pathlib import Path

from hubcore import corrections, librarian, queue, versions
from hubcore.layout import subjects
from hubcore.publish import HistoryBatch, Refusal, normalize_quote, publish
from hubcore.records import cited_lines
from hubcore.settings import Settings, SettingsError, Writer
from hubcore.subject_map import handle_map, map_entries


@dataclass(frozen=True)
class Day:
    source: queue.Source
    date: date
    lines: tuple[str, ...] | None
    owner_wrote: bool


@dataclass(frozen=True)
class Stretch:
    days: tuple[Day, ...]
    key: str

    def cite(self, day: date, quote: str) -> queue.Source | None:
        evidence = normalize_quote(quote)
        if evidence:
            for entry in self.days:
                if day == entry.date and any(evidence in normalize_quote(line) for line in entry.lines or ()):
                    return entry.source
        return None

    def prompt(
        self, settings: Settings, template: str, subject_map: str, today: date, participants: str
    ) -> librarian.Prompt:
        context = self.days[-1].source.context.splitlines()
        about = next((line for line in context if line.startswith("conversation: ")), "")
        header = f"reading date: {today}\n{about}"
        if participants:
            header += f"\npeople in this conversation: {participants}"
        text = "\n".join(f"{day.date} {line}" for day in self.days for line in day.lines or ())
        rendered = librarian.render(
            template,
            schema=librarian.WRITER_SCHEMA,
            owner=settings.owner.name,
            agent=settings.owner.agent,
            subjects=subject_map,
            header=header,
            text=text,
        )
        doubts = [f"- {day.date}: {reason}" for day in self.days for reason in day.source.doubts]
        if doubts:
            rendered = rendered.extended(
                "\n\nThis is a reread of the whole stretch. Return all supported lasting facts. "
                "Consider these doubts about the last reading:\n" + "\n".join(doubts)
            )
        return rendered


@dataclass(frozen=True)
class Failure:
    source_id: str
    until: date
    reason: str


@dataclass(frozen=True)
class Result:
    calls: int = 0
    landed: int = 0
    failures: tuple[Failure, ...] = ()
    busy: bool = False


def _days(settings: Settings, sources: list[queue.Source], owner: re.Pattern[str]) -> list[Day]:
    days = []
    for source in sources:
        assert source.history_day is not None
        text = versions.cited_text(settings, source)
        lines = tuple(versions.body(text).splitlines()) if text is not None else None
        days.append(Day(source, source.history_day, lines, any(owner.match(line) for line in lines or ())))
    return days


def _line_size(line: str) -> int:
    # The prompt prefixes each rendered line with the date and a space.
    return len(line) + 12


def _cut(days: list[Day], limit: int) -> Iterator[Stretch]:
    current: list[Day] = []
    size = 0
    for day in days:
        length = sum(map(_line_size, day.lines or ()))
        if current and size + length > limit:
            yield Stretch(tuple(current), f"{current[0].date}:{limit}")
            current, size = [], 0
        if length > limit and day.lines:
            # Keep the most recent complete lines for a day that cannot fit in one call.
            kept: list[str] = []
            remaining = limit
            for line in reversed(day.lines):
                if _line_size(line) > remaining:
                    break
                kept.append(line)
                remaining -= _line_size(line)
            lines = tuple(reversed(kept))
            if not lines and limit > 11:
                lines = (day.lines[-1][: limit - 11],)
            yield Stretch((replace(day, lines=lines),), f"{day.date}:{limit}")
        else:
            current.append(day)
            size += length
    if current:
        yield Stretch(tuple(current), f"{current[0].date}:{limit}")


def _grouped(days: list[Day], limit: int) -> Iterator[Stretch]:
    saved: dict[str, list[Day]] = defaultdict(list)
    for key, group in groupby(days, key=lambda day: day.source.history_stretch):
        if key:
            saved[key].extend(group)
        else:
            yield from _cut(list(group), limit)
    for key, members in saved.items():
        if len(members) == 1:
            yield Stretch(next(_cut(members, int(key.split(":")[1]))).days, key)
        else:
            yield Stretch(tuple(members), key)


def _stretches(settings: Settings, db: sqlite3.Connection, since: date, until: date) -> Iterator[Stretch]:
    name = re.escape(" ".join(settings.owner.name.splitlines()).strip())
    owner = re.compile(rf"^\d{{2}}:\d{{2}} {name}(?:: | reacted )")
    for _, versions_in_group in groupby(
        queue.history_sources(db, since, until), key=lambda source: source.history_group
    ):
        sources = list(versions_in_group)
        if not any(map(queue.history_due, sources)):
            continue
        days = _days(settings, sources, owner)
        wrote = any(day.owner_wrote for day in days if since <= day.date <= until)
        for stretch in sorted(_grouped(days, settings.history.part_chars), key=lambda part: part.days[0].date):
            if not any(queue.history_due(day.source) for day in stretch.days):
                continue
            if wrote or any(
                day.owner_wrote or day.lines is None or day.source.reread_was_read or day.source.state == "landed"
                for day in stretch.days
            ):
                yield stretch


def run(
    settings: Settings,
    db: sqlite3.Connection,
    *,
    since: date | None = None,
    until: date | None = None,
    limit: int | None = None,
    workers: int | None = None,
    dry_run: bool = False,
) -> Result:
    config = settings.history
    since, until = since or config.since, until or config.until
    workers = config.workers if workers is None else workers
    if since is None or until is None or since > until:
        raise SettingsError("history: give an inclusive since and until in date order")
    if not config.command:
        raise SettingsError("history.command: required for history")
    if (limit is not None and limit < 1) or workers < 1:
        raise SettingsError("history: limit and workers must be positive")
    template = librarian.load_template(settings, "history", config.writer_prompt, "history.writer_prompt")
    with librarian.one_pass(settings, dry_run=dry_run) as free:
        if not free:
            return Result(busy=True)
        return _read(settings, db, islice(_stretches(settings, db, since, until), limit), template, workers, dry_run)


def _read(
    settings: Settings,
    db: sqlite3.Connection,
    todo: Iterator[Stretch],
    template: str,
    workers: int,
    dry_run: bool,
) -> Result:
    paths: dict[str, set[Path]] = defaultdict(set)
    for path, _, (source_id, _) in cited_lines(settings):
        paths[source_id].add(path)
    maps: dict[frozenset[str], tuple[str, dict[str, str]]] = {}
    people = sorted(
        (subject for subject in subjects(settings).values() if subject.type == "person" and subject.status == "active"),
        key=lambda subject: (subject.scope, subject.title, subject.uid),
    )
    failures: list[Failure] = []
    calls = landed = 0
    today = datetime.now(settings.timezone).date()
    config = settings.history
    context = corrections.list_for(settings)
    writer = Writer((), config.command, workers, config.model_family)
    with ThreadPoolExecutor(max_workers=workers) as pool:

        def prepare(stretch: Stretch):
            if any(day.lines is None for day in stretch.days):
                return stretch, None, None
            scopes = frozenset(day.source.scope for day in stretch.days)
            if scopes not in maps:
                maps[scopes] = handle_map(map_entries(settings, scopes), template=template)
            offered, handles = maps[scopes]
            keys = {key for day in stretch.days for key in day.source.keys}
            participants = ", ".join(
                f"{handles.get(person.uid, person.uid)} ({person.title})"
                for person in people
                if not keys.isdisjoint(person.keys)
            )
            prompt = stretch.prompt(settings, template, offered, today, participants)
            found = [item for day in stretch.days for item in context.get(day.source.source_id, [])]
            if found:
                prompt = prompt.extended(corrections.context(found))
            return (
                stretch,
                librarian.IntakePart(prompt, frozenset(), handles=handles),
                pool.submit(librarian.call, settings, config.command, prompt, timeout=config.timeout),
            )

        active = deque(prepare(stretch) for stretch in islice(todo, workers))
        while active:
            stretch, part, future = active.popleft()
            sources = tuple(day.source for day in stretch.days)
            batch = HistoryBatch(
                sources, frozenset(path for item in sources for path in paths[item.source_id]), stretch.key, dry_run
            )
            source = sources[0]
            if part is None or future is None:
                reason = "source_missing"
                publish(settings, db, source, [], invalid=(Refusal(0, reason),), history=batch)
            else:
                counts, reason, _ = librarian.settle_replies(
                    settings,
                    db,
                    source,
                    [part],
                    [future.result()],
                    writer,
                    pool,
                    history=batch,
                    cite=stretch.cite,
                )
                calls += 1 + counts["calls"]
                landed += counts["landed"]
            if reason:
                failures.append(Failure(source.source_id, stretch.days[-1].date, reason))
            if (next_stretch := next(todo, None)) is not None:
                active.append(prepare(next_stretch))
    return Result(calls, landed, tuple(failures))
