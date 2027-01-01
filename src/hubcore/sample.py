"""Judges check records and skips against their sources and send doubts back to intake.

Weekly verdicts feed health and can flag subject changes for the nightly call.
"""

from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, date, datetime
from itertools import chain, islice, zip_longest
from typing import Any, NamedTuple

from hubcore import corrections, documents, librarian, queue, versions
from hubcore.layout import Subject, subjects, topic_key
from hubcore.publish import UnfiledDoubt, published_writers, record_writers, validate_reopen_reasons
from hubcore.records import Record, parse, record_id
from hubcore.settings import Judge, Settings, SettingsError
from hubcore.subject_map import handle_map, map_entries, resolve

WINDOW_SECONDS = 7 * 24 * 3600
STATE = "sample.json"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_ADDED_FILE = re.compile(r"^\+\+\+ b/(.+)$")


class _Candidate(NamedTuple):
    record: Record | None
    source: queue.Source | None

    @property
    def item(self) -> Record | queue.Source:
        item = self.record if self.record is not None else self.source
        assert item is not None
        return item

    @property
    def citation(self) -> str:
        item = self.item
        return f"{item.source_id}@{item.version}"


@dataclass(frozen=True)
class Selection:
    families: tuple[str, ...] = ()
    subject_types: tuple[str, ...] = ()
    since: date | None = None
    until: date | None = None
    records: tuple[str, ...] = ()
    versions: tuple[str, ...] = ()
    subjects: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError("sample: --since must be on or before --until")

    def matches(self, record: Record, subject: Subject | None) -> bool:
        return (
            (not self.subject_types or (subject is not None and subject.type in self.subject_types))
            and (self.since is None or record.day >= self.since)
            and (self.until is None or record.day <= self.until)
            and (not self.records or record_id(record) in self.records)
            and (
                not self.versions
                or record.version in self.versions
                or f"{record.source_id}@{record.version}" in self.versions
            )
            and (not self.subjects or record.subject in self.subjects)
        )


@dataclass(frozen=True)
class Verdict:
    record: str
    subject: str
    source_id: str
    family: str
    # Empty when the judge gave a usable verdict, else why the record was not judged.
    failed: str = ""
    supported: str = ""
    overstated: bool = False
    scope_ok: bool = True
    # A subject the judge read as the record's better home; empty when it is filed right.
    place: str = ""
    # Whether the record's own subject is a whole piece of work, a part of `of` or a duplicate of it.
    subject_is: str = "whole"
    of: str = ""
    worth: str = ""
    version: str = ""
    needs_sensitive: bool = False
    reason: str = ""
    judge_family: str = ""
    writer_inferred: bool = False

    @property
    def disagrees(self) -> bool:
        return not self.failed and (
            self.supported == "no" or self.overstated or not self.scope_ok or bool(self.place) or self.needs_sensitive
        )


@dataclass(frozen=True)
class Taken:
    taken_at: str
    head: str
    verdicts: tuple[Verdict, ...]
    # Keyed as the nightly call reads them: a subject id, or "<root id>:<topic key>" for an open topic.
    flags: dict[str, librarian.NightFlag]
    # Health has shown this sample's over-bar lines; a new sample starts unreported.
    reported: bool = False


def _git(settings: Settings, *args: str) -> str:
    result = subprocess.run(  # fixed git call inside the hub
        ["git", "-C", str(settings.root), *args], capture_output=True, text=True, check=True, timeout=300
    )
    return result.stdout


def new_records(settings: Settings) -> tuple[str, list[Record]]:
    """The hub's head and the records added in the week before its newest commit (hub time, not the clock)."""
    head, cutoff = _week_start(settings)
    return head, _records_since(settings, head, cutoff)


def _week_start(settings: Settings) -> tuple[str, int]:
    head = _git(settings, "rev-parse", "HEAD").strip()
    newest = int(_git(settings, "log", "-1", "--format=%ct", head).strip())
    return head, newest - WINDOW_SECONDS


def _records_since(settings: Settings, head: str, cutoff: int) -> list[Record]:
    base = _git(settings, "rev-list", "-1", f"--before={cutoff}", head).strip() or EMPTY_TREE
    return _added_records(settings, base, head)


def _weekly(settings: Settings, db: sqlite3.Connection) -> tuple[str, list[Record], list[queue.Source]]:
    head, cutoff = _week_start(settings)
    skips = queue.recent_skips(db, datetime.fromtimestamp(cutoff, UTC), other_than=documents.FAMILY)
    return (
        head,
        _records_since(settings, head, cutoff),
        [skip for skip in skips if queue.current_bytes(settings, skip) is not None],
    )


def _added_records(settings: Settings, base: str, head: str) -> list[Record]:
    diff = _git(settings, "diff", "--unified=0", "--no-renames", base, head, "--", settings.layout.records)
    found: list[Record] = []
    subject = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            added = _ADDED_FILE.match(line)
            parts = added.group(1).split("/") if added else []
            subject = parts[-3] if len(parts) >= 3 else ""
        elif line.startswith("+- ") and subject:
            record = parse(line[1:], subject)
            if record is not None:
                found.append(record)
    return found


def _candidates(
    db: sqlite3.Connection, records: list[Record], known: dict[str, Subject], selection: Selection
) -> Iterator[_Candidate]:
    sources: dict[tuple[str, str], queue.Source | None] = {}
    for record in records:
        if not selection.matches(record, known.get(record.subject)):
            continue
        key = (record.source_id, record.version)
        if key not in sources:
            sources[key] = queue.get(db, *key)
        source = sources[key]
        if not selection.families or (source is not None and source.family in selection.families):
            yield _Candidate(record, source)


def _draw(candidates: Iterator[_Candidate], size: int, head: str) -> list[_Candidate]:
    by_family: dict[str, list[_Candidate]] = defaultdict(list)
    for candidate in candidates:
        family = candidate.source.family if candidate.source else ""
        by_family[family].append(candidate)
    rng = random.Random(head)
    families = sorted(by_family)
    rng.shuffle(families)
    for family in families:
        rng.shuffle(by_family[family])
    # Take one per family per round. Small families use their full share of available candidates.
    rounds = zip_longest(*(by_family[family] for family in families))
    return list(islice((candidate for group in rounds for candidate in group if candidate is not None), size))


def judge_for(settings: Settings, source_id: str, writers: frozenset[str]) -> Judge | None:
    default = Judge(settings.sample.model_family, settings.sample.command)
    if not writers:
        return next(
            (judge for judge in settings.sample.judges if source_id.startswith(judge.prefixes)),
            default if default.command else None,
        )
    return next(
        (
            judge
            for judge in (*settings.sample.judges, default)
            if judge.command and judge.model_family and judge.model_family not in writers
        ),
        None,
    )


def _material(record: Record, subject: Subject | None, source: queue.Source, text: str, handles: dict[str, str]) -> str:
    where = record.subject
    if subject:
        where = f"{handles.get(subject.uid, subject.uid)} | {subject.type} | {subject.scope} | {subject.title}"
    topic = f"\nTopic: {record.topic}" if record.topic else ""
    context = f"\nContext the librarian was given with the source:\n{source.context}" if source.context else ""
    return (
        f"Record filed under: {where}{topic}\nDate: {record.day}\nKind: {record.kind}\n"
        f"Sensitive: {'yes' if record.sensitive else 'no'}\n"
        f"Statement: {record.statement}\nQuote: {record.quote}\n\n"
        f"Source {source.source_id}, scope settled as: {source.scope or 'not settled'}{context}\n\n"
        f"{versions.body(text)}"
    )


def _verdict(
    base: Verdict, reply: dict[str, Any] | None, known: dict[str, Subject], sensitive: bool, handles: dict[str, str]
) -> Verdict:
    """A verdict from a reply, or the base marked bad_reply. Failure is per record."""
    if reply is None:
        return replace(base, failed="bad_reply")
    supported, worth = reply.get("supported"), reply.get("worth")
    overstated, scope = reply.get("overstated"), reply.get("scope")
    place, subject_is, of = reply.get("place") or "right", reply.get("subject") or "whole", reply.get("of") or ""
    should_be_sensitive, reason = reply.get("should_be_sensitive", False), reply.get("reason", "")
    # A list or object where a code or id belongs is a wrong reply, never an error for the whole sample.
    if not all(isinstance(value, str) for value in (supported, worth, scope, place, subject_is, of, reason)):
        return replace(base, failed="bad_reply")
    place, of = resolve(place, handles), resolve(of, handles)
    if (
        supported not in {"yes", "partly", "no"}
        or worth not in {"yes", "marginal", "no"}
        or not isinstance(overstated, bool)
        or not isinstance(should_be_sensitive, bool)
        or scope not in {"right", "wrong"}
        or subject_is not in {"whole", "part", "duplicate"}
        or (place != "right" and place not in known)
    ):
        return replace(base, failed="bad_reply")
    # A flag that names no other known subject is dropped, not the verdict.
    if subject_is != "whole" and (of not in known or of == base.subject):
        subject_is, of = "whole", ""
    verdict = replace(
        base,
        supported=supported,
        overstated=overstated,
        scope_ok=scope == "right",
        place="" if place in {"right", base.subject} else place,
        subject_is=subject_is,
        of=of if subject_is != "whole" else "",
        worth=worth,
        needs_sensitive=should_be_sensitive and not sensitive,
        reason=" ".join(reason.split()),
    )
    return replace(base, failed="bad_reply") if verdict.disagrees and not verdict.reason else verdict


def _skip_verdict(base: Verdict, reply: dict[str, Any] | None) -> Verdict:
    supported, reason = (reply.get("supported"), reply.get("reason", "")) if reply is not None else (None, "")
    if supported not in ("yes", "no") or not isinstance(reason, str) or (supported == "no" and not reason.strip()):
        return replace(base, failed="bad_reply")
    return replace(base, supported=supported, reason=" ".join(reason.split()))


def _call(
    settings: Settings, command: tuple[str, ...], prompt: librarian.Prompt, skip: queue.Source | None
) -> librarian.Reply | None:
    if skip is not None and queue.current_bytes(settings, skip) is None:
        return None
    return librarian.call(settings, command, prompt)


def _flags(
    verdicts: list[Verdict], records: dict[str, Record], known: dict[str, Subject]
) -> dict[str, librarian.NightFlag]:
    """What the nightly call is asked again: a subject judged a part or duplicate, and a root topic judged
    another subject's work. The reason is the sampled record's own statement."""
    flags: dict[str, librarian.NightFlag] = {}
    for verdict in verdicts:
        record, own = records[verdict.record], known.get(verdict.subject)
        if own is None or own.status != "active":
            continue
        if own.type == "root" and record.topic and verdict.place:
            target = known[verdict.place]
            flags[f"{own.uid}:{topic_key(record.topic)}"] = librarian.NightFlag(
                f"proposes join into {target.uid} ({target.title}); a sampled record of this topic reads as "
                f"that subject's work: {record.statement}",
                verdict.judge_family,
            )
        elif own.type != "root" and verdict.of:
            target = known[verdict.of]
            what = "a part of" if verdict.subject_is == "part" else "the same work as"
            flags[own.uid] = librarian.NightFlag(
                f"proposes fold into {target.uid} ({target.title}); a sampled record reads as {what} that subject: "
                f"{record.statement}",
                verdict.judge_family,
            )
    return flags


def take(
    settings: Settings, db: sqlite3.Connection, *, selection: Selection = Selection(), dry_run: bool = False
) -> Taken:
    """Judge the weekly draw or every selected filing, reopening the versions in doubt."""
    if not settings.sample.command and not settings.sample.judges:
        raise SettingsError("sample.command: required for the sample")
    template = librarian.load_template(settings, "sample", settings.sample.prompt, "sample.prompt")
    weekly = selection == Selection()
    if weekly:
        head, found, skips = _weekly(settings, db)
    else:
        head = _git(settings, "rev-parse", "HEAD").strip()
        found = _added_records(settings, EMPTY_TREE, head)
        skips = []
    known = subjects(settings)
    candidates = _candidates(db, found, known, selection)
    chosen = (
        _draw(chain(candidates, (_Candidate(None, skip) for skip in skips)), settings.sample.size, head)
        if weekly
        else list(candidates)
    )
    writers = published_writers(settings, {candidate.citation for candidate in chosen}, head)
    skipped = {candidate.citation: candidate.source for candidate in chosen if candidate.record is None}
    skip_template = (
        librarian.load_template(settings, "sample-skip", settings.sample.skip_prompt, "sample.skip_prompt")
        if skipped
        else ""
    )
    entries = map_entries(settings, None)
    offered, handles = handle_map(entries, template=template)
    skip_offered, skip_handles = handle_map(entries, template=skip_template) if skipped else ("", {})
    context = corrections.for_sources(settings, (source for _, source in chosen if source is not None))
    prepared: list[tuple[Verdict, tuple[str, ...], librarian.Prompt]] = []
    for candidate in chosen:
        record, source = candidate
        item = candidate.item
        families = writers.get(candidate.citation, frozenset())
        if record is not None and len(families) > 1:
            families = record_writers(settings, record, families, head)
        base = Verdict(
            record_id(record) if record else "",
            record.subject if record else "",
            item.source_id,
            source.family if source else "",
            version=item.version,
            writer_inferred=not families,
        )
        text = None
        if source is not None:
            if record is not None:
                text = versions.cited_text(settings, source)
            elif (content := queue.current_bytes(settings, source)) is not None:
                text = content.decode("utf-8", errors="replace")
        if source is None or text is None:
            prepared.append((replace(base, failed="source_missing"), (), librarian.Prompt("")))
            continue
        if record is None and not families and (family := librarian.writer(settings, source.source_id).model_family):
            families = frozenset({family})
        judge = judge_for(settings, source.source_id, families)
        if judge is None:
            prepared.append((replace(base, failed="no_judge"), (), librarian.Prompt("")))
            continue
        brief, subject_map, header = template, offered, ""
        replaced = ""
        records = []
        if record is not None:
            material = _material(record, known.get(record.subject), source, text, handles)
        else:
            brief, subject_map = skip_template, skip_offered
            material = versions.body(text)
            if source.family == queue.DOCUMENT_TEXT:
                earlier, records = librarian.document_before(settings, db, source)
                if earlier is not None:
                    replaced = versions.replaced_text(earlier, material)
            else:
                earlier = versions.read_before(settings, db, source)
            if earlier is not None:
                marks = versions.new_lines(earlier, material)
                if marks is not None:
                    (material,) = versions.mark_parts([material], marks)
            header = f"Source: {source.source_id}\nSkip reason: {source.reason}\n{source.context}"
        prompt = librarian.render(
            brief,
            owner=settings.owner.name,
            agent=settings.owner.agent,
            subjects=subject_map,
            header=header,
            text=material,
        )
        if corrections_for_source := context.get(source.source_id):
            prompt = prompt.extended(corrections.context(corrections_for_source))
        if replaced:
            prompt = prompt.extended(
                "\n\nThe earlier wording of the marked parts comes next. A fact it already states in the same sense, "
                "or that a listed record already states, does not count as missed. A change in its certainty, "
                "condition or agreement does.\n" + replaced
            )
        elif records:
            prompt = prompt.extended("\n\nA fact a listed record already states does not count as missed.")
        if records:
            prompt = librarian.filing_list(prompt, "Records already filed from this document", records, skip_handles)
        prepared.append((replace(base, judge_family=judge.model_family), judge.command, prompt))
    with ThreadPoolExecutor(max_workers=settings.librarian.workers) as pool:
        futures = [
            pool.submit(_call, settings, command, prompt, source if record is None else None) if command else None
            for (record, source), (_, command, prompt) in zip(chosen, prepared, strict=True)
        ]
        verdicts: list[Verdict] = []
        for (record, _), (base, _, _), future in zip(chosen, prepared, futures, strict=True):
            if future is None:
                verdicts.append(base)
                continue
            reply = future.result()
            if reply is None:
                verdict = replace(base, failed="source_changed")
            elif reply.failed:
                verdict = replace(base, failed="call_failed")
            elif record is None:
                verdict = _skip_verdict(base, reply.value)
            else:
                verdict = _verdict(base, reply.value, known, record.sensitive, handles)
            verdicts.append(verdict)
    by_id = {record_id(record): record for record, _ in chosen if record is not None}
    taken = Taken(
        datetime.now(UTC).isoformat(timespec="seconds"),
        head,
        tuple(verdicts),
        _flags([v for v in verdicts if v.record and not v.failed], by_id, known),
    )
    if not dry_run:
        for verdict, doubt in _doubts(taken):
            if not verdict.record:
                source = skipped[f"{verdict.source_id}@{verdict.version}"]
                assert source is not None
                queue.reopen_skip(settings, source, doubt)
                continue
            try:
                queue.reopen(settings, verdict.source_id, verdict.version, [doubt])
            except UnfiledDoubt:
                # Intake can replace the filing while the judge reads it.
                continue
        if weekly:
            _save(settings, taken)
    return taken


def _doubts(taken: Taken) -> Iterator[tuple[Verdict, str]]:
    for verdict in taken.verdicts:
        if verdict.disagrees:
            target = verdict.record or "skip"
            yield verdict, f"sample {target}: {verdict.reason}"


def would_reopen(settings: Settings, db: sqlite3.Connection, taken: Taken) -> dict[str, list[str]]:
    planned: dict[str, list[str]] = defaultdict(list)
    for verdict, doubt in _doubts(taken):
        source = queue.reopen_target(db, verdict.source_id, verdict.version)
        if source is None:
            continue
        if verdict.record:
            try:
                validate_reopen_reasons(settings, source.source_id, queue.repair_versions(db, source), [doubt])
            except UnfiledDoubt:
                continue
        elif (
            source.state != "skipped"
            or source.version != verdict.version
            or queue.current_bytes(settings, source) is None
        ):
            continue
        planned[f"{source.source_id}@{source.version}"].append(doubt)
    return dict(planned)


def _save(settings: Settings, taken: Taken) -> None:
    path = settings.state / STATE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(taken), indent=1) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def load(settings: Settings) -> Taken | None:
    """The last sample taken, or None when there is none."""
    path = settings.state / STATE
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    names = {field.name for field in fields(Verdict)}
    rows = [{k: v for k, v in row.items() if k in names} for row in value["verdicts"]]
    for row in rows:
        # Samples saved before family labels used the prefix and default routes for every record.
        row.setdefault("writer_inferred", "judge_family" not in row)
    return Taken(
        value["taken_at"],
        value["head"],
        tuple(Verdict(**row) for row in rows),
        {
            key: librarian.NightFlag(flag) if isinstance(flag, str) else librarian.NightFlag(**flag)
            for key, flag in (value.get("flags") or {}).items()
        },
        bool(value.get("reported")),
    )


def clear_flags(settings: Settings, decided: frozenset[str]) -> None:
    """Drop the flags the nightly call decided; the rest are asked again the next night."""
    taken = load(settings)
    if taken is not None and taken.flags.keys() & decided:
        kept = {key: reason for key, reason in taken.flags.items() if key not in decided}
        _save(settings, replace(taken, flags=kept))


def counts(taken: Taken) -> dict[str, Any]:
    judged = [v for v in taken.verdicts if not v.failed]
    marginal: Counter[str] = Counter(v.family for v in judged if v.record and v.worth != "yes")
    return {
        "sampled": len(taken.verdicts),
        "judged": len(judged),
        "failed": dict(Counter(v.failed for v in taken.verdicts if v.failed)),
        "writer_inferred": len({(v.source_id, v.version) for v in taken.verdicts if v.writer_inferred}),
        "judges": dict(Counter(v.judge_family for v in judged if v.judge_family)),
        "unsupported": sum(bool(v.record) and v.supported == "no" for v in judged),
        "skips_judged": sum(not v.record for v in judged),
        "wrong_skips": sum(not v.record and v.supported == "no" for v in judged),
        "partly": sum(v.supported == "partly" for v in judged),
        "overstated": sum(v.overstated for v in judged),
        "wrong_scope": sum(not v.scope_ok for v in judged),
        "misplaced": sum(bool(v.place) for v in judged),
        "marginal": dict(marginal),
        "flags": len(taken.flags),
    }


def over_bar(settings: Settings, taken: Taken) -> list[tuple[str, list[str]]]:
    """Each measure whose count is over its bar, with the record ids that make it."""
    judged = [v for v in taken.verdicts if not v.failed]
    measures = (
        ("unsupported", settings.sample.unsupported, [v.record for v in judged if v.record and v.supported == "no"]),
        ("overstated", settings.sample.overstated, [v.record for v in judged if v.overstated]),
        ("wrong_scope", settings.sample.wrong_scope, [v.record for v in judged if not v.scope_ok]),
    )
    return [(name, ids) for name, bar, ids in measures if len(ids) > bar]


def report_over_bar(settings: Settings, taken: Taken) -> list[tuple[str, list[str]]]:
    """The measures over their bar the first time they are asked for, then nothing for this sample.

    It marks the sample reported as it returns them, so the caller must show what it gets.
    """
    if taken.reported:
        return []
    over = over_bar(settings, taken)
    if over:
        _save(settings, replace(taken, reported=True))
    return over
