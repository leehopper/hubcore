"""The staged and filed Claude report format."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, tzinfo

from hubcore.layout import header_fields, render_header, topic_key

FAMILY = "rundowns"
REPORTS = "reports"
PROVENANCE = "Claude wrote this secondhand summary. Only the turns under the owner's section are the owner's own words."
SUMMARY_HEADING = f"\n> {PROVENANCE}\n\n## Claude summary\n\n"
TURNS_HEADING = "\n\n## Owner's turns\n"
# A filed report can name the owner in both places.
_SUMMARY = re.compile(
    r"\n> Claude wrote this secondhand summary\. Only the turns under [^\n]+\n\n## Claude summary\n\n"
)
_TURNS = re.compile(r"\n\n## [^\n]+'s turns\n")
RECEIPT_TIME = " (receipt time)"


@dataclass(frozen=True)
class ReportTurn:
    time: datetime
    text: str
    receipt_time: bool = False

    def is_on(self, day: date, timezone: tzinfo) -> bool:
        return self.time.utcoffset() is not None and self.time.astimezone(timezone).date() == day


@dataclass(frozen=True)
class Report:
    kind: str
    project: str
    title: str
    day: date
    scope: str
    summary: str
    turns: tuple[ReportTurn, ...]
    conversation_id: str | None = None

    @property
    def identity(self) -> str:
        if self.conversation_id:
            return self.conversation_id
        normalized = topic_key(self.title)
        return f"title:{hashlib.sha256(json.dumps(normalized).encode()).hexdigest()}"

    @property
    def key(self) -> str:
        return hashlib.sha256(json.dumps(self.identity).encode()).hexdigest()

    @property
    def source_id(self) -> str:
        return f"{FAMILY}:report:{self.key}:{self.day.isoformat()}"


def _quote(text: str) -> str:
    # Prefix even empty lines so input Markdown cannot open or close a report section.
    return "\n".join(f"> {line}" for line in text.split("\n"))


def _unquote(block: str) -> str:
    lines = block.split("\n")
    if not all(line.startswith("> ") for line in lines):
        raise ValueError("expected a report quote block")
    return "\n".join(line[2:] for line in lines)


def render_report(report: Report) -> str:
    header = render_header(
        {
            "title": report.title,
            "source_id": report.source_id,
            "scope": report.scope,
            "date": report.day.isoformat(),
            "kind": report.kind,
            "project": report.project,
            "conversation_id": report.identity,
        }
    )
    turns = "".join(
        f"\n### {turn.time.isoformat()}{RECEIPT_TIME if turn.receipt_time else ''}\n{_quote(turn.text)}\n"
        for turn in report.turns
    )
    return f"{header}{SUMMARY_HEADING}{_quote(report.summary)}{TURNS_HEADING}{turns}"


def parse_report(text: str, timezone: tzinfo) -> Report | None:
    parts = _SUMMARY.split(text, maxsplit=1)
    if len(parts) != 2:
        return None
    header, body = parts
    if not header.startswith("---\n") or not header.endswith("\n---\n"):
        return None
    parts = _TURNS.split(body, maxsplit=1)
    if len(parts) != 2:
        return None
    summary, turns = parts
    if turns and not (turns.startswith("\n") and turns.endswith("\n")):
        return None
    fields = header_fields(header)
    try:
        day = date.fromisoformat(fields["date"])
        spoken = []
        for entry in turns[1:-1].split("\n\n") if turns else ():
            heading, sep, words = entry.partition("\n")
            if not heading.startswith("### ") or not sep:
                return None
            stamp = heading[4:]
            turn = ReportTurn(
                datetime.fromisoformat(stamp.removesuffix(RECEIPT_TIME)), _unquote(words), stamp.endswith(RECEIPT_TIME)
            )
            if not turn.is_on(day, timezone):
                return None
            spoken.append(turn)
        report = Report(
            fields["kind"],
            fields["project"],
            fields["title"],
            day,
            fields["scope"],
            _unquote(summary),
            tuple(spoken),
            fields["conversation_id"] or None,
        )
        if fields["source_id"] == report.source_id and report.title.strip() and report.summary.strip():
            return report
    except (KeyError, OverflowError, ValueError):
        pass
    return None
