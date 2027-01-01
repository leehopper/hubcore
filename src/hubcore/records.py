from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from hubcore.settings import Settings

# A proposal is something suggested, offered or advised and not yet agreed. Without it a writer
# had to file a tentative remark as a decision or a commitment, which overstates the source.
KINDS = frozenset({"decision", "ask", "commitment", "proposal", "status", "learned"})

RECORD_IDS = re.compile(r"\br-[0-9a-f]{12}\b")
_CITATION = re.compile(r" \((\S+)@([0-9a-f]{16})\)$")
_SUBJECT_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
_QUOTED = r'"(?:\\.|[^"\\])*"'
_RECORD_LINE = re.compile(
    r"- (r-[0-9a-f]{12}) (\d{4}-\d{2}-\d{2}) \[([^\]]+)\] (.*?) "
    rf"Quote: ({_QUOTED})(?: Topic: ({_QUOTED}))? \((\S+)@([0-9a-f]{{16}})\)"
)


def normalize_text(text: str) -> str:
    """Fold case, spacing, punctuation and emphasis, keeping table marks."""
    text = unicodedata.normalize("NFKC", text)
    punctuation = dict.fromkeys(range(0x2018, 0x201C), "'")
    punctuation.update(dict.fromkeys(range(0x201C, 0x2020), '"'))
    punctuation.update(dict.fromkeys((*range(0x2010, 0x2016), 0x2212), "-"))
    text = text.translate(punctuation)
    lines = (line.lstrip().lstrip("> ") for line in text.splitlines())
    # Writers often keep a quoted reply's markers inline when a quote spans its lines.
    text = re.sub(r"(?<!\S)>+(?!\S)", "", " ".join(lines))
    text = text.translate(str.maketrans("", "", "*_`"))
    return " ".join(text.split()).casefold()


_TABLE_MARK = re.compile(r"(?<!\S)(?:\||:?-{3,}:?)(?!\S)")


def normalize_quote(text: str) -> str:
    """Normalize source text and filed quotes for the same evidence check, which ignores table marks and rules."""
    return " ".join(_TABLE_MARK.sub("", normalize_text(text)).split())


@dataclass(frozen=True)
class Record:
    subject: str
    day: date
    kind: str
    statement: str
    quote: str
    source_id: str
    version: str
    sensitive: bool = False
    # A short title for the work a record under a root is about, which no closer subject covers.
    topic: str = ""

    def __post_init__(self) -> None:
        # Canonical whitespace makes the single-line representation lossless.
        object.__setattr__(self, "statement", " ".join(self.statement.split()))
        object.__setattr__(self, "quote", " ".join(self.quote.split()))
        object.__setattr__(self, "topic", " ".join(self.topic.split()))


def record_id(record: Record) -> str:
    content = "\0".join((record.source_id, record.version, record.subject, record.statement))
    return "r-" + hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


def label(record: Record) -> str:
    return f"{record.kind}, sensitive" if record.sensitive else record.kind


def render(record: Record) -> str:
    # A record line is trusted when read back, so no field may carry a line break into it.
    if record.kind not in KINDS:
        raise ValueError("record: invalid kind")
    if not record.source_id.isprintable() or any(char.isspace() for char in record.source_id):
        raise ValueError("source_id: must be one printable token")
    quote = json.dumps(record.quote, ensure_ascii=False)
    topic = f" Topic: {json.dumps(record.topic, ensure_ascii=False)}" if record.topic else ""
    return (
        f"- {record_id(record)} {record.day.isoformat()} [{label(record)}] {record.statement} "
        f"Quote: {quote}{topic} ({record.source_id}@{record.version})"
    )


def parse(line: str, subject: str) -> Record | None:
    match = _RECORD_LINE.fullmatch(line.rstrip("\n"))
    if not match:
        return None
    identifier, day, label, statement, quote, topic, source_id, version = match.groups()
    sensitive = label.endswith(", sensitive")
    kind = label.removesuffix(", sensitive")
    if kind not in KINDS:
        return None
    try:
        record = Record(
            subject,
            date.fromisoformat(day),
            kind,
            statement,
            json.loads(quote),
            source_id,
            version,
            sensitive,
            json.loads(topic) if topic else "",
        )
    except (ValueError, TypeError):
        return None
    return record if record_id(record) == identifier else None


def line_quote(line: str) -> str | None:
    """Read a filed quote even if the line's ID fails validation in its current subject."""
    match = _RECORD_LINE.fullmatch(line.rstrip())
    if match:
        try:
            return json.loads(match[5])
        except ValueError:
            pass
    return None


def record_path(settings: Settings, record: Record) -> Path:
    if not _SUBJECT_ID.fullmatch(record.subject):
        raise ValueError("subject: invalid id")
    return settings.root / settings.layout.records / record.subject / f"{record.day:%Y}" / f"{record.day:%m-%d}.md"


def read_records(settings: Settings, subject_id: str) -> list[Record]:
    """Every record filed under a subject's id, in date order."""
    if not _SUBJECT_ID.fullmatch(subject_id):
        raise ValueError("subject: invalid id")
    folder = settings.root / settings.layout.records / subject_id
    if not folder.resolve().is_relative_to(settings.root):
        return []
    found: list[Record] = []
    # The folder also holds dated notes, named for their day and a title; only a day's own file has records.
    for path in sorted(folder.glob("*/[0-9][0-9]-[0-9][0-9].md")):
        if not path.resolve().is_relative_to(settings.root):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            record = parse(line, subject_id)
            if record is not None:
                found.append(record)
    return sorted(found, key=lambda record: record.day)


def record_files(settings: Settings) -> Iterator[Path]:
    """The day files under subject IDs, with dated notes left out."""
    folder = settings.root / settings.layout.records
    for subject in sorted(folder.iterdir()) if folder.is_dir() else ():
        if not _SUBJECT_ID.fullmatch(subject.name):
            continue
        for path in sorted(subject.glob("*/[0-9][0-9]-[0-9][0-9].md")):
            if path.is_file() and path.resolve().is_relative_to(settings.root):
                yield path


def line_citation(line: str) -> tuple[str, str] | None:
    """Read the trailing citation even when the rest of the record does not parse."""
    match = _CITATION.search(line.rstrip())
    return (match[1], match[2]) if match else None


def cited_lines(settings: Settings, paths: Iterable[Path] | None = None) -> Iterator[tuple[Path, str, tuple[str, str]]]:
    for path in record_files(settings) if paths is None else paths:
        for line in path.read_bytes().splitlines():
            text = line.decode("utf-8", errors="replace")
            if citation := line_citation(text):
                yield path, text, citation


def citations(settings: Settings) -> dict[tuple[str, str], set[Path]]:
    """Every source version a parseable record cites, with the files that cite it, for queue recovery."""
    found: dict[tuple[str, str], set[Path]] = {}
    for path in record_files(settings):
        for record in _parsed(path, path.parent.parent.name):
            found.setdefault((record.source_id, record.version), set()).add(path)
    return found


def _parsed(path: Path, subject: str) -> list[Record]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    return [record for line in lines if (record := parse(line, subject)) is not None]


def cites(path: Path, source_id: str, version: str) -> bool:
    """Whether this record file holds a record citing the version now."""
    return any((r.source_id, r.version) == (source_id, version) for r in _parsed(path, path.parent.parent.name))
