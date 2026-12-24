"""Which subjects are active, measured from the hub's own latest record day, and the map of them."""

from __future__ import annotations

import fcntl
from datetime import UTC, date, datetime, timedelta

from hubcore.layout import Subject, subjects, topic_key
from hubcore.publish import repository_branch, write_commit
from hubcore.records import read_records
from hubcore.settings import Settings

ACTIVE = timedelta(days=45)


def _record_days(settings: Settings) -> dict[str, date]:
    """Each subject's latest own record day, from its dated file paths. The key "" holds the hub's earliest day."""
    days: dict[str, date] = {}
    for path in (settings.root / settings.layout.records).glob("*/*/*.md"):
        if not path.is_file() or not path.resolve().is_relative_to(settings.root):
            continue
        try:
            day = date.fromisoformat(f"{path.parent.name}-{path.stem}")
        except ValueError:
            continue
        uid = path.parent.parent.name
        days[uid] = max(days.get(uid, day), day)
        days[""] = min(days.get("", day), day)
    return days


def latest_day(settings: Settings) -> date | None:
    """The hub's latest record day, or None before its first record. Windows are measured from it, not the clock."""
    return max((day for uid, day in _record_days(settings).items() if uid), default=None)


def _made(uid: str) -> date:
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    value = 0
    for char in uid:
        value = (value << 5) | alphabet.index(char)
    try:
        return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value >> 80)).date()
    except OverflowError:
        return date.min


def quiet(settings: Settings, known: dict[str, Subject] | None = None) -> frozenset[str]:
    """Active subjects other than people and roots with no activity in 45 days of the hub's own time."""
    own = _record_days(settings)
    first = own.pop("", None)
    latest = max(own.values(), default=None)
    # A hub with less history than the window cannot tell quiet from not yet seen: a subject made
    # before the hub's first record has had no chance to show its work.
    if first is None or latest is None or latest - first < ACTIVE:
        return frozenset()
    known = subjects(settings) if known is None else known
    last = {uid: max(_made(uid), own.get(uid, date.min)) for uid in known}
    # A taken topic's records sit in its root's files, so each such root is read once.
    holders = {(root, topic_key(title)): s.uid for s in known.values() for root, title in s.topics}
    for root in sorted({root for root, _ in holders}):
        for record in read_records(settings, root):
            holder = holders.get((root, topic_key(record.topic)))
            if holder is not None:
                last[holder] = max(last[holder], record.day)
    for subject in known.values():
        if subject.status == "folded" and subject.into in last:
            last[subject.into] = max(last[subject.into], last[subject.uid])
    return frozenset(
        uid
        for uid, subject in known.items()
        if subject.status == "active" and subject.type not in {"person", "root"} and latest - last[uid] > ACTIVE
    )


def map_entry_prefix(uid: str) -> str:
    return f"- {uid} | "


def map_content(settings: Settings, known: dict[str, Subject]) -> bytes:
    """Render the map for the given subject state, including edits that have yet to land."""
    hidden = quiet(settings, known)
    active = (s for s in known.values() if s.status == "active" and s.uid not in hidden)
    lines = [
        f"{map_entry_prefix(subject.uid)}{subject.type} | {subject.scope} | {subject.title}"
        + (f" | {subject.about}" if subject.about else "")
        + "\n"
        for subject in sorted(active, key=lambda subject: (subject.title, subject.uid))
    ]
    return "".join(lines).encode()


def write_map(settings: Settings) -> None:
    (settings.root / "map.md").write_bytes(map_content(settings, subjects(settings)))


def refresh_map(settings: Settings) -> bool:
    """Refresh the active subject list in one commit when it changes."""
    with (settings.state / "publish.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if repository_branch(settings) != settings.branch:
            raise ValueError("wrong_branch")
        path = settings.root / "map.md"
        content = map_content(settings, subjects(settings))
        if path.exists() and path.read_bytes() == content:
            return False
        write_commit(settings, {path: content}, "map: refresh")
        return True
