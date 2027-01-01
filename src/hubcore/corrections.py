"""Create immutable owner sources and look them up by the source they correct."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from hubcore import queue, versions
from hubcore.layout import header_fields, render_header
from hubcore.records import RECORD_IDS, normalize_quote
from hubcore.secret_scan import GITLEAKS_CONFIG, secret_findings
from hubcore.settings import Settings

FOLDER = "raw/corrections"
FAMILY = "correction"
_REASON = re.compile(r"Corrects (r-[0-9a-f]{12}(?:\s*,\s*r-[0-9a-f]{12})*):\s*(\S[\s\S]*)")


@dataclass(frozen=True)
class Correction:
    source: queue.Source
    original: str
    original_version: str
    targets: tuple[str, ...]
    day: date
    words: str
    sensitive: bool


def reasons(values: list[str]) -> tuple[tuple[str, ...], str]:
    targets: dict[str, None] = {}
    words: dict[str, None] = {}
    for value in dict.fromkeys(value.strip() for value in values if value.strip()):
        match = _REASON.fullmatch(value)
        if match is None:
            raise ValueError("correct: use Corrects r-…[, r-…]: <owner's words>")
        if len(normalize_quote(match[2]).split()) < 3:
            raise ValueError("correct: give the correction as a full sentence of the owner's words")
        targets.update(dict.fromkeys(RECORD_IDS.findall(match[1])))
        words[match[2]] = None
    if not targets:
        raise ValueError("correct: at least one reason is required")
    return tuple(targets), "\n\n".join(words)


def _source(version: str, scope: str, keys: tuple[str, ...], day: date, sensitive: bool) -> queue.Source:
    context = f"The owner said this on {day}. Use {day} as the record date."
    if sensitive:
        context += " Mark these records sensitive."
    return queue.Source(
        f"{FAMILY}:{version}",
        version,
        FAMILY,
        f"{FOLDER}/{version}.md",
        scope,
        datetime.combine(day, datetime.min.time(), tzinfo=UTC),
        context=context,
        keys=keys,
    )


def prepare(
    original: queue.Source, version: str, targets: tuple[str, ...], words: str, day: date, sensitive: bool
) -> tuple[Correction, bytes]:
    content = (
        render_header(
            {
                "corrects": original.source_id,
                "version": version,
                "records": " ".join(targets),
                "day": day.isoformat(),
                "scope": original.scope,
                "keys": json.dumps(original.keys, ensure_ascii=False),
                "sensitive": "true" if sensitive else "false",
            }
        )
        + words
        + "\n"
    ).encode()
    source = _source(queue.content_version(content), original.scope, original.keys, day, sensitive)
    item = Correction(source, original.source_id, version, targets, day, words, sensitive)
    return item, content


def scan(settings: Settings, source: queue.Source, content: bytes) -> str:
    config = settings.extra.get("capture", {})
    bin_dir = config.get("bin_dir") if isinstance(config, dict) else None
    try:
        flagged = secret_findings(
            [(source.path, content)],
            settings.root / GITLEAKS_CONFIG,
            bin_dir=str(Path(bin_dir).expanduser()) if isinstance(bin_dir, str) else None,
        )
    except (OSError, ValueError):
        return "secret_scan_failed"
    return "secret_refused" if flagged else ""


def _parse(text: str) -> Correction:
    fields = header_fields(text)
    day = date.fromisoformat(fields["day"])
    keys = tuple(json.loads(fields["keys"]))
    sensitive = fields["sensitive"] == "true"
    source = _source(queue.content_version(text.encode()), fields["scope"], keys, day, sensitive)
    return Correction(
        source,
        fields["corrects"],
        fields["version"],
        tuple(fields["records"].split()),
        day,
        versions.body(text).rstrip("\n"),
        sensitive,
    )


def _read(path: Path) -> Correction | None:
    try:
        item = _parse(path.read_bytes().decode())
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        return None
    return item if path.stem == item.source.version else None


def list_for(settings: Settings, source_ids: Set[str] | None = None) -> dict[str, list[Correction]]:
    found: dict[str, list[Correction]] = defaultdict(list)
    folder = settings.root / FOLDER
    if source_ids == set() or folder.resolve() != folder:
        return found
    for path in sorted(folder.glob("*.md")):
        if (
            path.is_file()
            and not path.is_symlink()
            and (item := _read(path))
            and (source_ids is None or item.original in source_ids)
        ):
            found[item.original].append(item)
    return found


def for_sources(settings: Settings, sources: Iterable[queue.Source]) -> dict[str, list[Correction]]:
    from hubcore import document_reads

    aliases = None
    groups: dict[str, set[str]] = {}
    for source in sources:
        if source.family == queue.DOCUMENT_TEXT and aliases is None:
            aliases = document_reads.joined_sources(settings)
        groups[source.source_id] = versions.source_ids(settings, source, aliases)
    found = list_for(settings, {uid for ids in groups.values() for uid in ids})
    return {key: [item for uid in sorted(ids) for item in found.get(uid, ())] for key, ids in groups.items()}


def is_source(source: queue.Source) -> bool:
    return source.source_id == f"{FAMILY}:{source.version}" and source.path == f"{FOLDER}/{source.version}.md"


def read(settings: Settings, source: queue.Source) -> Correction | None:
    if not is_source(source):
        return None
    path = settings.root / source.path
    if path != path.resolve():
        return None
    try:
        text = versions.cited_text(settings, source)
        return _parse(text) if text is not None else None
    except (KeyError, ValueError, TypeError):
        return None


def record_ids(items: Iterable[Correction]) -> set[str]:
    return {identifier for item in items for identifier in item.targets}


def repair_reasons(ids: Iterable[str]) -> list[str]:
    return [f"{identifier} needs repair after an owner correction" for identifier in sorted(ids)]


def context(items: Sequence[Correction]) -> str:
    if not items:
        return ""
    return (
        "\n\nOwner corrections\n"
        "The owner said the following on the dates shown. Use these words as context. "
        "Do not file the claim the owner corrected as true or repeat the corrected fact in a record for this source. "
        "Quote only the source you are reading for its records. Keep the source's other facts and records as they are. "
        "Replace or withdraw a named record even if a doubt asks you to confirm the old claim. "
        "If the source itself gives newer evidence dated after a correction, follow the newer evidence.\n"
        + "\n".join(
            f"- {item.day} · {item.original} · {', '.join(item.targets)}: {item.words}"
            for item in sorted(items, key=lambda item: item.day)
        )
    )
